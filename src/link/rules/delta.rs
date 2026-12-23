//! Source-local input tuples. Every destination is subscribed, including
//! unresolved names and rejected edges. Only non-clean results need rows.
//! Rebind a local position only under an identical ordered input digest.

mod addresses;
pub(super) mod pages;
pub(super) mod relations;
pub(super) mod reverse;
use super::env::{Cx, Endpoint, Env, Role};
use super::inputs::{Key, Stamp};
use super::offers::Offers;
use super::selector::EndField;
use super::{Kept, Row};
use crate::link::intern::Sid;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::{Deserialize, Serialize};
use std::hash::Hash;

pub(super) fn module_key(cx: Cx<'_>, module: Sid) -> Key {
    let mut stamp = Stamp::default();
    let dst = cx.module_endpoint(module);
    let env = Env::new(cx, None, dst, dst);
    (cx.text(module), dst.path, dst.at.is_some()).hash(&mut stamp);
    if let Some(at) = dst.at {
        cx.rules.labels.exports_of[at as usize].hash(&mut stamp);
    }
    for field in [
        EndField::Registry,
        EndField::Lifecycle,
        EndField::HandoutZones,
        EndField::Door,
        EndField::Excluded,
        EndField::ModuleContext,
    ] {
        env.read_endpoint(&dst, field).hash(&mut stamp);
    }
    for (i, field) in cx.rules.labels.fields.iter().enumerate() {
        if !field.on_symbol {
            env.read_endpoint(&dst, EndField::Field(i, None))
                .hash(&mut stamp);
        }
    }
    stamp.key()
}

struct Inputs<'a> {
    cx: Cx<'a>,
    slots: &'a FxHashMap<Sid, u32>,
    ranks: Key,
    modules: &'a FxHashMap<Sid, Key>,
    offers: Option<&'a Offers>,
}

impl Inputs<'_> {
    fn symbol(&self, stamp: &mut Stamp, dst: Endpoint<'_>, text: Option<&str>) {
        let cx = self.cx;
        let env = Env::new(cx, None, dst, dst);
        (
            dst.external,
            dst.unresolved,
            dst.path,
            dst.module.map(|m| cx.text(m)),
        )
            .hash(stamp);
        if dst.unresolved {
            return;
        }
        text.hash(stamp);
        if text.is_some() {
            for field in [EndField::Kind, EndField::Decl] {
                env.read_endpoint(&dst, field).hash(stamp);
            }
            for (i, field) in cx.rules.labels.fields.iter().enumerate() {
                if field.on_symbol {
                    env.read_endpoint(&dst, EndField::Field(i, None))
                        .hash(stamp);
                }
            }
        }
        (env.hands_out(&dst) as u8).hash(stamp);
        if let Some(at) = dst.at {
            for (i, export) in cx.rules.exports.iter().enumerate() {
                if cx.rules.labels.exports_of[at as usize] & (1 << i) != 0 {
                    (cx.rules.export_member(cx.link, export, text) as u8).hash(stamp);
                }
            }
        }
    }

    fn digest(&self, ids: &[u32]) -> (Key, FxHashSet<u64>, usize) {
        let cx = self.cx;
        let link = cx.link;
        let e = &link.edges;
        let mut stamp = Stamp::default();
        self.ranks.hash(&mut stamp);
        let mut modules = FxHashSet::default();
        let mut reads = FxHashSet::default();
        let mut hits = 0;
        // Reverse pages store only tokens. Keep one scratch string per
        // source instead of retaining a copy of every dotted prefix.
        let mut scratch = String::new();
        let mut subscribe = |tag: char, text: &str| {
            scratch.clear();
            scratch.push(tag);
            scratch.push_str(text);
            reads.insert(pages::token(&scratch));
        };
        let mut symbols = FxHashSet::default();
        let mut dsts = Vec::new();
        for (local, &id) in ids.iter().enumerate() {
            super::producers::origin(link, id).hash(&mut stamp);
            stamp.edge(cx, id, local);
            let (shape, detail) = e.shape_of(id);
            let src = cx.src_endpoint(id);
            (
                src.path,
                cx.text(shape),
                cx.text(detail),
                cx.text(e.use_of(id)),
                cx.text(e.producer_of(id)),
                e.seen_ctx(id),
                cx.rules.ordinal(id),
            )
                .hash(&mut stamp);
            // The chosen name depends on competing exports, their audience,
            // and hand-outs. Absence is an answer too.
            if let Some(offers) = self.offers {
                for target in e.targets_of(id) {
                    subscribe('o', cx.text(target.m));
                }
                offers.of(cx, id, src).hash(&mut stamp);
            }
            for role in [Role::Origin, Role::Surface, Role::Via] {
                cx.dst_endpoints(id, role, &mut dsts);
                if role == Role::Origin {
                    dsts.push(src);
                }
                for &dst in &dsts {
                    if let Some(m) = dst.module
                        && modules.insert(m)
                    {
                        subscribe('m', cx.text(m));
                        let key = if let Some(&key) = self.modules.get(&m) {
                            hits += 1;
                            key
                        } else {
                            module_key(cx, m)
                        };
                        self.slots.get(&m).hash(&mut stamp);
                        key.hash(&mut stamp);
                    }
                    if symbols.insert((
                        dst.module,
                        dst.symbol,
                        dst.external.is_some(),
                        dst.unresolved,
                    )) {
                        let text = cx.symbol_text(dst.symbol);
                        if let Some(text) = &text {
                            // An added module or namespace may take ownership at a longer prefix.
                            let mut prefix = text.as_ref();
                            while !prefix.is_empty() {
                                // The module itself was subscribed above, even for
                                // the first symbol encountered in that module.
                                if dst.module.is_some_and(|m| cx.text(m) == prefix) {
                                    break;
                                }
                                subscribe('m', prefix);
                                let Some((head, _)) = prefix.rsplit_once('.') else {
                                    break;
                                };
                                prefix = head;
                            }
                        }
                        self.symbol(&mut stamp, dst, text.as_deref());
                    }
                }
            }
        }
        (stamp.key(), reads, hits)
    }
}

#[derive(Default, Serialize, Deserialize)]
struct Part {
    addresses: Vec<crate::link::address::WriterAddress>,
    guard: Key,
    reads: Vec<u64>,
    stored: relations::Stored,
    key: Key,
    rows: Vec<(usize, Row, Option<String>)>,
    kept: Vec<(usize, Kept)>,
}

pub(super) struct Delta {
    index: reverse::Index,
    pages: pages::Pages,
    pub(super) chunks: Vec<(u32, Vec<u8>)>,
    pub(super) visited: usize,
    pub(super) label_hits: usize,
    pub(super) full: bool,
    parts: FxHashMap<Sid, Part>,
    ids: FxHashMap<Sid, Vec<u32>>,
    book: addresses::Book,
    local: FxHashMap<u32, u32>,
    pub(super) rebound: usize,
    pub(super) repaired: bool,
    pub(super) row_scan: usize,
    pub(super) dirty: Vec<u32>,
    pub(super) restored: usize,
}

impl Delta {
    fn save_address(&mut self, m: Sid, id: u32) -> u32 {
        if let Some(&slot) = self.local.get(&id) {
            return slot;
        }
        let part = self.parts.get_mut(&m).expect("selected source");
        let slot = part.addresses.len() as u32;
        part.addresses.push(self.book.address(id));
        self.ids.entry(m).or_default().push(id);
        self.local.insert(id, slot);
        slot
    }

    fn modules(cx: Cx<'_>) -> FxHashMap<Sid, Vec<u32>> {
        let mut ids = FxHashMap::default();
        for &m in &cx.rules.modules {
            ids.entry(m).or_default();
        }
        for (m, _) in cx.link.index.source_lists() {
            ids.entry(m).or_default();
        }
        ids
    }
    fn ranks(cx: Cx<'_>) -> Key {
        let mut stamp = Stamp::default();
        for rule in &cx.rules.rules {
            if let super::RuleKind::Reach(r) = &rule.kind {
                let names: Vec<_> = super::Rules::kind_sids(cx.link, &r.edges)
                    .iter()
                    .map(|&s| cx.text(s))
                    .collect();
                names.hash(&mut stamp);
            }
        }
        stamp.key()
    }

    fn slots(
        cx: Cx<'_>,
        ids: &FxHashMap<Sid, Vec<u32>>,
        old: &mut FxHashMap<String, Part>,
        previous: &mut reverse::Index,
        pages: &mut pages::Pages,
    ) -> FxHashMap<Sid, u32> {
        let mut next = old
            .values()
            .map(|p| p.stored.slot + 1)
            .max()
            .unwrap_or_default();
        // Rebase all slots after sustained create/delete churn. Never
        // reuse a vacant number under an older compiled hop.
        if next as usize > ids.len().saturating_mul(4).saturating_add(4096) {
            old.clear();
            pages.reset();
            *previous = reverse::Index::default();
            next = 0;
        }
        let mut slots = FxHashMap::default();
        let mut names: Vec<_> = ids.keys().copied().collect();
        names.sort_unstable_by_key(|&m| cx.text(m));
        for m in names {
            let slot = old.get(cx.text(m)).map_or_else(
                || {
                    next += 1;
                    next - 1
                },
                |p| p.stored.slot,
            );
            slots.insert(m, slot);
        }
        slots
    }

    pub(super) fn select(
        cx: Cx<'_>,
        offers: Option<&Offers>,
        data: &[u8],
        read: pages::Read<'_>,
    ) -> Self {
        Self::checked(cx, offers, data, read).unwrap_or_else(|| {
            let mut cold =
                Self::checked(cx, offers, &[], read).expect("cold selection reads no page");
            cold.repaired = true;
            cold
        })
    }
    #[expect(
        clippy::too_many_lines,
        reason = "select readers and merge their changed subscriptions together"
    )]
    fn checked(
        cx: Cx<'_>,
        offers: Option<&Offers>,
        data: &[u8],
        read: pages::Read<'_>,
    ) -> Option<Self> {
        let mut pages = pages::Pages::default();
        let (mut old, mut previous) = pages.open(data)?;
        let ranks = Self::ranks(cx);
        let pinned = previous.pinned(cx, ranks);
        let rebind = pinned.is_none();
        let mut ids = FxHashMap::default();
        let slots = if let Some(slots) = pinned {
            slots
        } else {
            pages.fetch(cx, &mut old, read, None)?;
            ids = Self::modules(cx);
            Self::slots(cx, &ids, &mut old, &mut previous, &mut pages)
        };
        let inputs = Inputs {
            cx,
            slots: &slots,
            ranks,
            modules: &cx.rules.journal.endpoints,
            offers,
        };
        let (index, changed, full) = previous.select(&inputs, &old, &mut pages, read, rebind)?;
        if full {
            // The source index has one list per populated (kind, module).
            // Visit those lists once instead of probing every combination.
            for (m, rows) in cx.link.index.source_lists() {
                ids.get_mut(&m)?.extend_from_slice(rows);
            }
            for list in ids.values_mut() {
                list.sort_unstable();
            }
        } else {
            pages.fetch(cx, &mut old, read, Some(&changed))?;
            for &m in &changed {
                if !rebind && old.get(cx.text(m))?.stored.slot != slots[&m] {
                    return None;
                }
                ids.insert(m, cx.link.index.source_rows(m));
            }
        }
        let work: Vec<_> = changed
            .iter()
            .filter_map(|m| ids.get(m).map(|edges| (*m, edges)))
            .collect();
        let visited = work.len();
        let results: Vec<_> = cx.rules.pool.install(|| {
            work.par_iter()
                .map(|(m, edges)| (*m, inputs.digest(edges)))
                .collect()
        });
        let mut keys = FxHashMap::default();
        let mut label_hits = 0;
        for (m, (key, reads, hits)) in results {
            label_hits += hits;
            let mut list: Vec<_> = reads.into_iter().collect();
            list.sort_unstable();
            let name = cx.text(m);
            let before = old.get(name).map_or(&[][..], |p| p.reads.as_slice());
            pages.patch(slots[&m], before, &list, read)?;
            if old
                .get(name)
                .is_none_or(|p| p.key != key || p.reads != list)
            {
                pages.mark(name);
            }
            keys.insert(m, (key, list));
        }
        // At this point no other source can be selected. Whole-result
        // folds still consume the clean positives in graph order.
        let dirty = if data.is_empty() {
            // A first image covers every edge in graph order.
            (0..cx.link.edges.len() as u32).collect()
        } else {
            let mut dirty = Vec::new();
            for (m, (key, _)) in &keys {
                if old.get(cx.text(*m)).is_none_or(|p| p.key != *key) {
                    dirty.extend_from_slice(&ids[m]);
                }
            }
            dirty.sort_unstable();
            dirty
        };
        pages.fetch(cx, &mut old, read, None)?;
        if !rebind && old.len() != slots.len() {
            return None;
        }
        let book = addresses::Book::new(cx.link);
        let mut rebound = 0;
        let mut ids = FxHashMap::default();
        let mut parts = FxHashMap::default();
        for &m in slots.keys() {
            let found = old
                .remove(cx.text(m))
                .filter(|p| keys.get(&m).is_none_or(|(key, _)| *key == p.key));
            let part = if let Some(mut part) = found {
                let bound = part.bind(cx.text(m), &book)?;
                rebound += bound.len();
                ids.insert(m, bound);
                if let Some((_, reads)) = keys.remove(&m) {
                    part.reads = reads;
                }

                part
            } else {
                let (key, reads) = keys.remove(&m)?;
                ids.insert(m, Vec::new());
                Part {
                    key,
                    reads,
                    stored: relations::Stored {
                        slot: slots[&m],
                        ..Default::default()
                    },
                    ..Part::default()
                }
            };
            parts.insert(m, part);
        }

        let restored = cx.link.edges.len() - dirty.len();
        Some(Self {
            visited,
            label_hits,
            full,
            index,
            pages,
            chunks: Vec::new(),
            parts,
            ids,
            local: FxHashMap::default(),
            repaired: false,
            rebound,
            row_scan: book.scanned,
            book,
            dirty,
            restored,
        })
    }
    pub(super) fn merge(
        &mut self,
        cx: Cx<'_>,
        rows: &mut [Vec<Row>],
        kept: &mut [Vec<Kept>],
    ) -> Result<(), String> {
        for (index, batch) in rows.iter().enumerate() {
            for row in batch {
                let mut saved = row.clone();
                saved.edge = self.save_address(cx.link.module_of_edge(row.edge), row.edge);
                saved.src_module = 0;
                saved.dst_module = None;
                self.parts
                    .get_mut(&cx.link.module_of_edge(row.edge))
                    .unwrap()
                    .rows
                    .push((index, saved, row.dst_module.map(|m| cx.text(m).to_owned())));
            }
        }
        for (index, batch) in kept.iter().enumerate() {
            for k in batch {
                let mut saved = k.clone();
                saved.id = self.save_address(cx.link.module_of_edge(k.id), k.id);
                self.parts
                    .get_mut(&cx.link.module_of_edge(k.id))
                    .unwrap()
                    .kept
                    .push((index, saved));
            }
        }
        for (&m, part) in &mut self.parts {
            if part.guard == Key::default() && !part.addresses.is_empty() {
                part.guard = part.seal(cx.text(m));
            }
        }
        self.pages
            .write(cx, &self.parts, &self.index, &mut self.chunks)?;
        if self.restored == 0 {
            return Ok(());
        }
        for batch in rows.iter_mut() {
            batch.clear();
        }
        for batch in kept.iter_mut() {
            batch.clear();
        }
        for (m, part) in self.parts.drain() {
            let ids = &self.ids[&m];
            for (index, mut row, dst) in part.rows {
                row.edge = *ids.get(row.edge as usize).ok_or("lost row")?;
                row.src_module = m;
                row.dst_module = dst
                    .map(|s| cx.it().get(&s).ok_or("lost destination"))
                    .transpose()?;
                rows.get_mut(index).ok_or("lost rule")?.push(row);
            }
            for (index, mut k) in part.kept {
                k.id = *ids.get(k.id as usize).ok_or("lost cover edge")?;
                kept.get_mut(index).ok_or("lost cover")?.push(k);
            }
        }
        for batch in rows {
            batch.sort_by_key(|r| r.edge);
        }
        for batch in kept {
            batch.sort_by_key(|r| r.id);
        }
        Ok(())
    }
}
