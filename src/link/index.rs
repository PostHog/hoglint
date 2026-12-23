//! Candidate indexes over every edge, core and pack: by kind, by resolved origin, by source
//! module and by spelling. In the pack phase a query builds the one index it reads, and a pack
//! edge drops them all (`EdgeIndex::forget`). The freeze builds the two the rules read, by kind
//! and by source module (`build_by_kind`, `build_sources`); after it nothing builds an index.
//! The rules read them through `&self`. Every `&mut` route goes through a `Link` method:
//! `pack_ids_of_kind`, `pack_ids_to` (the binding's `ids_to` and native pack queries),
//! `pack_ids_spelled`, `pack_ids_from` and `pack_source_modules`; on a frozen link each only
//! reads, or finds its index built. Ids are edge positions, so every answer is in graph order.

use super::heap;
use super::intern::{EMPTY, Interner, Sid};
use super::produce::EdgeStore;
use super::resolve::Ent;
use rustc_hash::{FxHashMap, FxHashSet};

/// What a read of an index rules read says when the link was not frozen first.
const UNBUILT: &str =
    "the rules read a link that was not frozen (Link::freeze builds their indexes)";

#[derive(Default)]
pub struct EdgeIndex {
    by_kind: Option<FxHashMap<Sid, Vec<u32>>>,
    by_target: FxHashMap<Sid, FxHashMap<Ent, Vec<u32>>>,
    by_source: Option<FxHashMap<(Sid, Sid), Vec<u32>>>,
    source_order: Option<FxHashMap<Sid, Vec<Sid>>>,
    by_spelling: FxHashMap<Sid, FxHashMap<Sid, Vec<u32>>>,
}

/// Sorted union of id lists.
fn merged<'a>(lists: impl Iterator<Item = &'a Vec<u32>>) -> Vec<u32> {
    let mut out: Vec<u32> = lists.flatten().copied().collect();
    out.sort_unstable();
    out.dedup();
    out
}

fn lists_heap<K>(table: &FxHashMap<K, Vec<u32>>) -> usize {
    heap::map(table) + table.values().map(heap::vec).sum::<usize>()
}

impl EdgeIndex {
    /// Use the frozen postings for rebinding. The selection step should
    /// never read a clean edge merely to find its source.
    pub(super) fn source_lists(&self) -> impl Iterator<Item = (Sid, &[u32])> {
        self.by_source
            .as_ref()
            .expect(UNBUILT)
            .iter()
            .map(|(&(_, m), ids)| (m, ids.as_slice()))
    }

    pub(super) fn source_rows(&self, m: Sid) -> Vec<u32> {
        let mut out: Vec<_> = self
            .by_kind
            .as_ref()
            .expect(UNBUILT)
            .keys()
            .flat_map(|&kind| self.module_ids(kind, m))
            .copied()
            .collect();
        out.sort_unstable();
        out
    }

    /// Estimated heap bytes (`Link::heap`).
    pub fn heap(&self) -> usize {
        let mut out = self.by_kind.as_ref().map_or(0, lists_heap);
        out += heap::map(&self.by_target) + self.by_target.values().map(lists_heap).sum::<usize>();
        out += self.by_source.as_ref().map_or(0, lists_heap);
        if let Some(order) = &self.source_order {
            out += heap::map(order) + order.values().map(heap::vec).sum::<usize>();
        }
        out + self.by_spelling.values().map(lists_heap).sum::<usize>()
    }

    /// Drops every index: the edges changed.
    pub(super) fn forget(&mut self) {
        *self = EdgeIndex::default();
    }

    pub fn of_kind(&mut self, edges: &EdgeStore, kind: Sid) -> &[u32] {
        let by_kind = self.by_kind.get_or_insert_with(|| {
            let mut out: FxHashMap<Sid, Vec<u32>> = FxHashMap::default();
            for id in 0..edges.len() as u32 {
                out.entry(edges.kind_of(id)).or_default().push(id);
            }
            out
        });
        by_kind.get(&kind).map_or(&[], Vec::as_slice)
    }

    /// Edges of `kind` whose resolved origin is one of `targets`. Each kind's index is built on
    /// its first query, over that kind's edges only.
    pub fn to_targets(&mut self, edges: &EdgeStore, kind: Sid, targets: &[Ent]) -> Vec<u32> {
        if !self.by_target.contains_key(&kind) {
            let ids = self.of_kind(edges, kind).to_vec();
            let mut out: FxHashMap<Ent, Vec<u32>> = FxHashMap::default();
            for id in ids {
                for &target in edges.targets_of(id) {
                    let ids = out.entry(target).or_default();
                    if ids.last() != Some(&id) {
                        ids.push(id);
                    }
                }
            }
            self.by_target.insert(kind, out);
        }
        let by_target = &self.by_target[&kind];
        merged(targets.iter().filter_map(|t| by_target.get(t)))
    }

    /// `to_targets` on a frozen link, which builds no index: the edges of `kind` read one by
    /// one.
    pub fn to_targets_read(&self, edges: &EdgeStore, kind: Sid, targets: &[Ent]) -> Vec<u32> {
        let targets: FxHashSet<Ent> = targets.iter().copied().collect();
        self.kind_ids(kind)
            .iter()
            .copied()
            .filter(|&id| {
                edges
                    .targets_of(id)
                    .iter()
                    .any(|target| targets.contains(target))
            })
            .collect()
    }

    /// Builds the index by source module (`module_ids`, `module_order`), if it is not built.
    pub(super) fn build_sources(&mut self, edges: &EdgeStore, module_of: impl Fn(u32) -> Sid) {
        if self.by_source.is_some() {
            return;
        }
        let mut by_source: FxHashMap<(Sid, Sid), Vec<u32>> = FxHashMap::default();
        let mut order: FxHashMap<Sid, Vec<Sid>> = FxHashMap::default();
        for id in 0..edges.len() as u32 {
            let (kind, module) = (edges.kind_of(id), module_of(id));
            let ids = by_source.entry((kind, module)).or_default();
            if ids.is_empty() {
                order.entry(kind).or_default().push(module);
            }
            ids.push(id);
        }
        self.by_source = Some(by_source);
        self.source_order = Some(order);
    }

    /// Builds the index by kind (`kind_ids`), if it is not built.
    pub(super) fn build_by_kind(&mut self, edges: &EdgeStore) {
        self.of_kind(edges, EMPTY);
    }

    /// `of_kind`, read only: the index must be built (`build_by_kind`).
    pub fn kind_ids(&self, kind: Sid) -> &[u32] {
        let by_kind = self.by_kind.as_ref().expect(UNBUILT);
        by_kind.get(&kind).map_or(&[], Vec::as_slice)
    }

    /// Edges of `kind` from one source module: the index must be built (`build_sources`).
    pub fn module_ids(&self, kind: Sid, module: Sid) -> &[u32] {
        let by_source = self.by_source.as_ref().expect(UNBUILT);
        by_source.get(&(kind, module)).map_or(&[], Vec::as_slice)
    }

    /// Source modules of `kind`, in the order their first edge appears: the index must be built
    /// (`build_sources`).
    pub fn module_order(&self, kind: Sid) -> &[Sid] {
        let order = self.source_order.as_ref().expect(UNBUILT);
        order.get(&kind).map_or(&[], Vec::as_slice)
    }

    /// Edges of `kind` whose surface ends in one of `names` (the last dotted part), resolved or
    /// not: what a pack turns into an unknown edge when the origin does not resolve. Each kind's
    /// index is built on its first query, so a pack that asks about one kind reads only its edges.
    pub fn spelled(
        &mut self,
        it: &mut Interner,
        edges: &EdgeStore,
        kind: Sid,
        names: &[Sid],
    ) -> Vec<u32> {
        if !self.by_spelling.contains_key(&kind) {
            let mut out: FxHashMap<Sid, Vec<u32>> = FxHashMap::default();
            let ids = self.of_kind(edges, kind).to_vec();
            for i in ids {
                let surface = edges.surface_of(i);
                if surface != EMPTY {
                    out.entry(it.last(surface)).or_default().push(i);
                }
            }
            self.by_spelling.insert(kind, out);
        }
        let by_spelling = &self.by_spelling[&kind];
        merged(names.iter().filter_map(|name| by_spelling.get(name)))
    }

    /// `spelled` on a frozen link, which builds no index and interns nothing: the edges of
    /// `kind` read one by one.
    pub fn spelled_read(
        &self,
        it: &Interner,
        edges: &EdgeStore,
        kind: Sid,
        names: &[&str],
    ) -> Vec<u32> {
        let names: FxHashSet<&str> = names.iter().copied().collect();
        self.kind_ids(kind)
            .iter()
            .copied()
            .filter(|&id| {
                let surface = edges.surface_of(id);
                surface != EMPTY && names.contains(super::rules::env::last_part(it.s(surface)))
            })
            .collect()
    }
}
