//! Which edges a rule reads, and in what order it judges them (rule order).

use crate::link::Link;
use crate::link::intern::Sid;
use crate::link::scope::Res;
use rustc_hash::FxHashMap;

impl Link {
    /// Edges a rule sees: kind in `kinds` (every kind when empty), resolution
    /// not not-applicable, contexts meeting `include` (any bit) and avoiding `exclude`; in id
    /// order.
    pub fn candidates(&self, kinds: &[Sid], include: u8, exclude: u8) -> Vec<u32> {
        let every: Vec<u32>;
        let lists: Vec<&[u32]> = if kinds.is_empty() {
            every = (0..self.edges.len() as u32).collect();
            vec![&every]
        } else {
            kinds
                .iter()
                .map(|&kind| self.index.kind_ids(kind))
                .collect()
        };
        let mut out: Vec<u32> = lists
            .into_iter()
            .flatten()
            .copied()
            .filter(|&id| self.sees(id, include, exclude))
            .collect();
        out.sort_unstable();
        out
    }

    /// Whether a rule over contexts `include` and `exclude` sees edge `id`: its resolution is
    /// not not-applicable, and its contexts meet `include` (any bit) and avoid `exclude`.
    pub fn sees(&self, id: u32, include: u8, exclude: u8) -> bool {
        self.edges.res_of(id) != Res::NotApplicable && self.edges.context_ok(id, include, exclude)
    }

    /// Positions into `ids` in the order a rule judges its edges: kind by kind as `kinds` lists
    /// them, then source module by source module in the order each module's first edge of that
    /// kind appears, then graph order. None when an id's kind is not in `kinds`.
    pub fn rule_order(&self, ids: &[u32], kinds: &[Sid]) -> Option<Vec<u32>> {
        let rank: FxHashMap<Sid, u32> = kinds
            .iter()
            .enumerate()
            .map(|(at, &kind)| (kind, at as u32))
            .collect();
        let mut first: FxHashMap<(Sid, Sid), u32> = FxHashMap::default();
        let mut keyed = Vec::with_capacity(ids.len());
        for (at, &id) in ids.iter().enumerate() {
            let kind = self.edges.kind_of(id);
            let module = self.module_of_edge(id);
            let start = if let Some(&start) = first.get(&(kind, module)) {
                start
            } else {
                let start = self.ids_from(kind, module).first().copied().unwrap_or(id);
                first.insert((kind, module), start);
                start
            };
            keyed.push((*rank.get(&kind)?, start, id, at as u32));
        }
        keyed.sort_unstable();
        Some(keyed.into_iter().map(|(_, _, _, at)| at).collect())
    }

    /// The edges of `kind` in graph order.
    pub fn ids_of_kind(&self, kind: Sid) -> &[u32] {
        self.index.kind_ids(kind)
    }
}
