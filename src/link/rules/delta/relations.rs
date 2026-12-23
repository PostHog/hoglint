//! Ordered compact adjacency and cycle contributions share the same source
//! subscription as local judgments, including rejected edges. Retain the
//! slot of a changed module so an unrelated listing edit cannot retarget a hop.

use super::{Delta, Key};
use crate::link::intern::Sid;
use crate::link::rules::{Judgment, RuleKind, Rules, columns::Part, cycle::PairRow, env::Cx};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};

type Pair = (u32, u32, Judgment, Option<(String, String)>);
#[derive(Default, serde::Serialize, serde::Deserialize)]
pub(super) struct Stored {
    pub(super) slot: u32,
    pub(super) hops: Vec<(usize, Vec<u8>)>,
    pub(super) pairs: Vec<(usize, Pair)>,
}

#[derive(Default)]
pub(in crate::link::rules) struct Relations {
    pub(in crate::link::rules) slots: usize,
    pub(in crate::link::rules) hops: FxHashMap<usize, Vec<Part>>,
    pub(in crate::link::rules) cycles: FxHashMap<usize, Vec<PairRow>>,
    pub(in crate::link::rules) source_names: usize,
    pub(in crate::link::rules) updates: usize,
    pub(in crate::link::rules) hits: usize,
    pub(in crate::link::rules) keys: FxHashMap<Sid, Key>,
}

impl Delta {
    pub(in crate::link::rules) fn stage(&mut self, cx: Cx<'_>, indices: &[usize]) -> Relations {
        let mut out = Relations::default();
        let mut slots = FxHashMap::default();
        for (&m, p) in &self.parts {
            slots.insert(cx.text(m), p.stored.slot);
            out.keys.insert(m, p.key);
            out.slots = out.slots.max(p.stored.slot as usize + 1);
        }
        let unique: FxHashSet<_> = self
            .dirty
            .iter()
            .map(|&id| cx.link.module_of_edge(id))
            .collect();
        let selected: FxHashSet<_> = unique
            .into_iter()
            .map(|id| cx.text(id).to_owned())
            .collect();
        out.source_names = selected.len();
        // Each stored adjacency belongs to one source. Preserve rule order
        // and split only large source sets across the existing worker pool.
        let mut batches = Vec::new();
        if selected.len() > 512 {
            let names: Vec<_> = selected.iter().collect();
            for batch in names.chunks(256) {
                batches.push(batch.iter().copied().cloned().collect::<FxHashSet<_>>());
            }
        }
        for &i in indices {
            let Some(rule) = cx.rules.rules.get(i) else {
                continue;
            };
            let count = match &rule.kind {
                RuleKind::Reach(r) => {
                    let build = |set: &FxHashSet<String>| {
                        Rules::reach_parts(cx, r, set, &|name| slots.get(name).copied())
                    };
                    let changed = if batches.is_empty() {
                        build(&selected)
                    } else {
                        cx.rules
                            .pool
                            .install(|| batches.par_iter().flat_map_iter(build).collect())
                    };
                    let count = changed.len();
                    for (_, name, bytes) in changed {
                        let m = cx.it().get(&name).expect("known source");
                        self.parts.get_mut(&m).unwrap().stored.hops.push((i, bytes));
                    }
                    out.hops.insert(i, Vec::new());
                    count
                }
                RuleKind::Cycle(r) => {
                    let ids = crate::link::rules::dirty_candidates(cx.link, &self.dirty, &r.edges);
                    let rows = cx.rules.pair_inputs(cx, r, &ids);
                    for row in rows {
                        let m = cx.link.module_of_edge(row.edge);
                        let slot = self.save_address(m, row.edge);
                        self.parts
                            .get_mut(&m)
                            .unwrap()
                            .stored
                            .pairs
                            .push((i, (slot, row.target, row.judgment, row.pair)));
                    }
                    out.cycles.insert(i, Vec::new());
                    ids.len()
                }
                _ => continue,
            };
            out.updates += count;
        }
        self.bind(cx, &selected, &mut out);
        out
    }

    fn bind(&self, cx: Cx<'_>, selected: &FxHashSet<String>, out: &mut Relations) {
        for (&m, p) in &self.parts {
            let name = cx.text(m);
            if !selected.contains(name) {
                out.hits += p.stored.hops.len() + p.stored.pairs.len();
            }
            for (i, bytes) in &p.stored.hops {
                out.hops
                    .get_mut(i)
                    .unwrap()
                    .push((p.stored.slot, name.to_owned(), bytes.clone()));
            }
            for (i, (address, target, judgment, pair)) in &p.stored.pairs {
                // Every saved slot was checked before accepting the source page.
                let edge = self.ids[&m][*address as usize];
                out.cycles.get_mut(i).unwrap().push(PairRow {
                    edge,
                    target: *target,
                    judgment: *judgment,
                    pair: pair.clone(),
                    src_module: Some(m),
                    named: None,
                });
            }
        }
        for parts in out.hops.values_mut() {
            parts.sort_unstable_by(|a, b| a.1.cmp(&b.1));
        }
        for rows in out.cycles.values_mut() {
            rows.sort_by_key(|r| r.edge);
        }
    }
}
