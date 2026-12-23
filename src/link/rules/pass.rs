//! The shared pass over the edges: every edge that a judged rule or an edge cover reads is read
//! once, its source and the destinations of each role it is read in, and then judged by each rule
//! and cover that reads it.
//!
//! A rule's rows come out as its own pass over its candidates gives them: grouped by edge in id
//! order, an edge's destinations in order. What follows per rule (`uses_at_import`, rule order,
//! an inventory's first identity) reads only the rule's own rows. A cover's kept destinations go
//! back to the cover's own order, where `required` reads them one by one.

use super::conflicts::Met;
use super::coverage::{Cover, Kept, cover_edges, kept_at};
use super::delta::Delta;
use super::env::{Cx, Endpoint, Env, Role};
use super::offers::Offers;
use super::{
    CHUNK, Judged, Judgment, Prepared, Row, RuleKind, Rules, Verdict, Words, decide, keeps,
    origins_of, uses_at_import,
};
use crate::link::Link;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};

/// A judged rule's rows before its `offered` keeps some, and its `offered`.
pub type JudgedRows = Result<(Vec<Row>, Option<bool>), String>;

/// The kinds, included and excluded contexts of a judged rule: the rules with the same key see
/// the same candidates.
type CandidateKey<'r> = (&'r [String], u8, u8);

/// The candidates of each key the rules of a pass read, in id order.
type Candidates<'r> = FxHashMap<CandidateKey<'r>, Vec<u32>>;

/// A judged rule picked for a pass: its candidates' key, and the edges it sees when they are fewer
/// than its candidates (a signature rule, or a pass `near` an edge).
struct Picked<'r> {
    id: &'r str,
    rule: &'r Judged,
    key: CandidateKey<'r>,
    own: Option<Vec<u32>>,
}

/// One judged rule of the pass and the edges it sees, in id order.
struct Judging<'r> {
    id: &'r str,
    rule: &'r Judged,
    ids: &'r [u32],
}

impl<'r> Judging<'r> {
    fn of(picked: &'r [Picked<'r>], candidates: &'r Candidates<'r>) -> Vec<Judging<'r>> {
        picked
            .iter()
            .map(|one| Judging {
                id: one.id,
                rule: one.rule,
                ids: match &one.own {
                    Some(own) => own,
                    None => candidates.get(&one.key).map_or(&[][..], Vec::as_slice),
                },
            })
            .collect()
    }
}

/// The kinds an edge cover pins, None for every edge: the covers with the same kinds read the
/// same edges.
type CoverKey<'r> = Option<&'r [String]>;

/// The edges of each cover key the covers of a pass read, in id order.
type CoverIds<'r> = FxHashMap<CoverKey<'r>, Vec<u32>>;

fn cover_key(cover: &Cover) -> CoverKey<'_> {
    match cover {
        Cover::Edges { kinds, .. } => kinds.as_deref(),
        _ => None,
    }
}

/// One edge cover of the pass and its edges in id order.
struct Covering<'r> {
    cover: &'r Cover,
    ids: &'r [u32],
}

impl<'r> Covering<'r> {
    /// The edges `cover` reads, added to `ids` in id order when no cover before it read them.
    fn read<'c>(link: &Link, cover: &'c Cover, ids: &mut CoverIds<'c>) {
        ids.entry(cover_key(cover)).or_insert_with(|| {
            let mut edges = cover_edges(link, cover);
            edges.sort_unstable();
            edges
        });
    }

    fn of(cover: &'r Cover, ids: &'r CoverIds<'r>) -> Covering<'r> {
        let ids = ids.get(&cover_key(cover)).map_or(&[][..], Vec::as_slice);
        Covering { cover, ids }
    }

    /// The kept destinations, found in id order, in the order of the cover's edges
    /// (`cover_edges`); an edge's destinations keep their order.
    fn in_order(&self, link: &Link, kept: Vec<Kept>) -> Vec<Kept> {
        if kept.is_empty() {
            return kept;
        }
        let mut by_edge: FxHashMap<u32, Vec<Kept>> = FxHashMap::default();
        for one in kept {
            by_edge.entry(one.id).or_default().push(one);
        }
        let mut out = Vec::new();
        for id in cover_edges(link, self.cover) {
            if let Some(found) = by_edge.remove(&id) {
                out.extend(found);
            }
        }
        out
    }
}

/// A chunk reuses the storage for destinations and environments across its edges.
#[derive(Default)]
struct Buffers<'a> {
    destinations: Vec<Endpoint<'a>>,
    envs: [Vec<Env<'a>>; 3],
}

/// One edge as the pass reads it. Only roles filled for this edge can read the buffers.
pub(crate) struct Ends<'a, 'b> {
    pub(crate) cx: Cx<'a>,
    pub id: u32,
    pub src: Endpoint<'a>,
    filled: [bool; 3],
    buffers: &'b mut Buffers<'a>,
}

impl<'a, 'b> Ends<'a, 'b> {
    fn new(cx: Cx<'a>, id: u32, buffers: &'b mut Buffers<'a>) -> Self {
        Self {
            cx,
            id,
            src: cx.src_endpoint(id),
            filled: [false; 3],
            buffers,
        }
    }

    /// The environment of each destination of the edge as `role` reads its destinations.
    pub(crate) fn envs(&mut self, role: Role) -> &[Env<'a>] {
        let at = role as usize;
        let envs = &mut self.buffers.envs[at];
        if !self.filled[at] {
            let (cx, id, src) = (self.cx, self.id, self.src);
            let dsts = &mut self.buffers.destinations;
            cx.dst_endpoints(id, role, dsts);
            envs.clear();
            envs.extend(dsts.iter().map(|&dst| Env::new(cx, Some(id), src, dst)));
            self.filled[at] = true;
        }
        envs
    }
}

/// What one pass found: per judged rule its rows, per edge cover its kept destinations.
struct Found {
    rows: Vec<Vec<Row>>,
    kept: Vec<Vec<Kept>>,
}

impl Found {
    fn new(judging: &[Judging], covers: &[Covering]) -> Found {
        Found {
            rows: judging.iter().map(|_| Vec::new()).collect(),
            kept: covers.iter().map(|_| Vec::new()).collect(),
        }
    }
}

impl Rules {
    /// The rows of rule `index` as `judge` gives them, before `offered` keeps some, and the
    /// rule's `offered`. With `near`, only the edges of that edge's module are judged: every input
    /// of a row's offer lies there (`uses_at_import` reads one module).
    pub(super) fn judged(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        near: Option<u32>,
    ) -> JudgedRows {
        let cx = self.cx(link, met)?;
        let mut candidates = Candidates::default();
        let picked = [self.pick(cx.link, met, index, near, &mut candidates)?];
        let (mut rows, _) = self.judged_with(cx, &Judging::of(&picked, &candidates), &[]);
        rows.pop()
            .unwrap_or_else(|| Err(format!("no rule {index} in the plan")))
    }

    fn select(
        &self,
        cx: Cx<'_>,
        indices: &[usize],
        previous: Option<&[u8]>,
        read: &dyn Fn(u32) -> Option<Vec<u8>>,
    ) -> Option<Delta> {
        let link = cx.link;
        // A contested field can produce a conflict on a short-circuited
        // read. Use the complete shared pass for such plans.
        previous.filter(|_| !self.touch).map(|data| {
            let offers = indices
                .iter()
                .any(|&i| {
                    self.rules.get(i).is_some_and(
                        |r| matches!(&r.kind, RuleKind::Judge(j) if j.offered.is_some()),
                    )
                })
                .then(|| {
                    let inputs = self
                        .export_inputs
                        .get_or_init(|| super::ExportInputs::read(self, link));
                    self.offers.get_or_init(|| Offers::read(self, link, inputs))
                });
            let ignored = Met::default();
            Delta::select(
                Cx {
                    met: &ignored,
                    ..cx
                },
                offers,
                data,
                read,
            )
        })
    }
    fn subscribe<'a>(
        link: &Link,
        delta: Option<&Delta>,
        j: &'a Judged,
        candidates: &mut Candidates<'a>,
    ) {
        if let Some(d) = delta {
            let e = &j.edges;
            candidates
                .entry((e.kinds.as_slice(), e.include, e.exclude))
                .or_insert_with(|| super::dirty_candidates(link, &d.dirty, e));
        }
    }
    fn subscribe_cover<'a>(
        link: &Link,
        delta: Option<&Delta>,
        cover: &'a Cover,
        cover_ids: &mut CoverIds<'a>,
    ) {
        if let Some(d) = delta {
            let key = cover_key(cover);
            cover_ids.entry(key).or_insert_with(|| match key {
                None => d.dirty.clone(),
                Some(names) => {
                    let kinds = super::known_kinds(link, names).unwrap_or_default();
                    d.dirty
                        .iter()
                        .copied()
                        .filter(|&id| kinds.contains(&link.edges.kind_of(id)))
                        .collect()
                }
            });
        } else {
            Covering::read(link, cover, cover_ids);
        }
    }
    #[expect(
        clippy::too_many_lines,
        reason = "one pass over candidates and its preparation statistics"
    )]
    pub fn prepare_from(
        &self,
        link: &Link,
        met: &Met,
        indices: &[usize],
        previous: Option<&[u8]>,
        read: &dyn Fn(u32) -> Option<Vec<u8>>,
    ) -> Result<Prepared, String> {
        let pass_met = Met::default();
        let cx = self.cx(link, &pass_met)?;
        let link = cx.link;
        let mut delta = self.select(cx, indices, previous, read);
        // When every edge needs judgment, use the frozen indexes just
        // as a full pass does. Keep the delta to record the results.
        let partial = delta.as_ref().filter(|d| d.restored != 0);
        let mut candidates = Candidates::default();
        let mut picked = Vec::new();
        let mut judged = Vec::new();
        let mut cover_ids = CoverIds::default();
        let mut covered = Vec::new();
        for &index in indices {
            let Some(rule) = self.rules.get(index) else {
                continue;
            };
            match &rule.kind {
                RuleKind::Judge(j) => {
                    Self::subscribe(link, partial, j, &mut candidates);
                    if let Ok(found) = self.pick(link, &pass_met, index, None, &mut candidates) {
                        picked.push(found);
                        judged.push(index);
                    }
                }
                RuleKind::Coverage { covers: all, .. } => {
                    for (at, cover) in all.iter().enumerate() {
                        if matches!(cover, Cover::Edges { .. }) {
                            Self::subscribe_cover(link, partial, cover, &mut cover_ids);
                            covered.push((index, at, cover));
                        }
                    }
                }
                _ => {}
            }
        }
        let judging = Judging::of(&picked, &candidates);
        let covers: Vec<Covering> = covered
            .iter()
            .map(|&(_, _, cover)| Covering::of(cover, &cover_ids))
            .collect();
        let mut relations = None;
        let (rows, kept) = if let Some(d) = &mut delta {
            let offers = self.offers_for(link, &judging);
            for c in offers.iter().flat_map(|o| &o.met) {
                cx.met.meet(c.clone());
            }
            let mut found = self.pass(cx, &judging, &covers, offers);
            // Uses and the import that receives their offer always
            // belong to the same source. Selection supplies every edge
            // of a changed source in graph order, including pack edges.
            // Fold before saving it so restoring positives needs no
            // candidate surfaces. Inventory and rule order remain global.
            for (one, rows) in judging.iter().zip(&mut found.rows) {
                if one.rule.uses_at_import {
                    *rows = uses_at_import(link, std::mem::take(rows));
                }
            }
            relations = Some(d.stage(cx, indices));
            d.merge(cx, &mut found.rows, &mut found.kept)?;
            Self::ordered(link, &judging, &covers, found, true)
        } else {
            self.judged_with(cx, &judging, &covers)
        };
        let counts: Vec<_> = judging
            .iter()
            .map(|one| {
                // Keep the full path's original candidate count without a
                // second walk of the destination arrays.
                if previous.is_none() {
                    return (one.id.to_owned(), one.ids.len());
                }
                let count = one
                    .ids
                    .iter()
                    .map(|&id| match one.rule.edges.role {
                        Role::Origin => link.edges.targets_of(id).len().max(1),
                        Role::Via => link.edges.via_of_id(id).len(),
                        Role::Surface => 1,
                    })
                    .sum::<usize>();
                (one.id.to_owned(), count)
            })
            .collect();
        let mut held = Prepared {
            label_hits: delta.as_ref().map_or(0, |d| d.label_hits),
            address_stats: delta
                .as_ref()
                .map(|d| (d.rebound, d.row_scan, d.repaired))
                .unwrap_or_default(),
            full: delta.as_ref().is_none_or(|d| d.full),
            chunks: delta
                .as_mut()
                .map_or_else(Vec::new, |d| std::mem::take(&mut d.chunks)),
            visited: delta.as_ref().map_or(self.modules.len(), |d| d.visited),
            edges_judged: counts.iter().map(|(_, n)| n).sum(),
            counts,
            previous: vec![],
            next: vec![],
            hits: 0,
            rebuilt: 0,
            relations,
            restored: delta.as_ref().map_or(0, |d| d.restored),
            rules: self.id,
            rows: FxHashMap::default(),
            kept: FxHashMap::default(),
            met: pass_met.sorted(),
        };
        held.meet_in(met);
        for (index, rows) in judged.into_iter().zip(rows) {
            held.rows.insert(index, Self::kept_rows(rows));
        }
        for ((index, at, _), kept) in covered.into_iter().zip(kept) {
            held.kept.insert((index, at), kept);
        }
        Ok(held)
    }

    /// The kept destinations of edge cover `cover`, in the cover's order, read now.
    pub(super) fn cover_kept(&self, cx: Cx<'_>, cover: &Cover) -> Vec<Kept> {
        let mut ids = CoverIds::default();
        Covering::read(cx.link, cover, &mut ids);
        let (_, mut kept) = self.judged_with(cx, &[], &[Covering::of(cover, &ids)]);
        kept.pop().unwrap_or_default()
    }

    /// The rows a rule with `offered` keeps by their offer; every row for one with none.
    pub(super) fn kept_rows(judged: JudgedRows) -> Result<Vec<Row>, String> {
        let (mut rows, offered) = judged?;
        if let Some(wanted) = offered {
            rows.retain(|row| keeps(wanted, row));
        }
        Ok(rows)
    }

    /// Judged rule `index` picked for a pass, with its candidates added to `candidates` when the
    /// rules picked before it did not read them.
    fn pick<'r>(
        &'r self,
        link: &Link,
        met: &Met,
        index: usize,
        near: Option<u32>,
        candidates: &mut Candidates<'r>,
    ) -> Result<Picked<'r>, String> {
        let (id, rule) = self.rule_as(index, "judge", |kind| match kind {
            RuleKind::Judge(found) => Some(found),
            _ => None,
        })?;
        let edges = &rule.edges;
        self.read_sources(self.cx(link, met)?, edges);
        let key = (edges.kinds.as_slice(), edges.include, edges.exclude);
        let all = candidates
            .entry(key)
            .or_insert_with(|| self.candidates(link, edges));
        let mut own = rule
            .signature
            .as_ref()
            .map(|signature| signature.seen(link, all.clone()));
        if let Some(edge) = near {
            let module = link.module_of_edge(edge);
            let mut ids = own.unwrap_or_else(|| all.clone());
            ids.retain(|&id| link.module_of_edge(id) == module);
            own = Some(ids);
        }
        Ok(Picked { id, rule, key, own })
    }

    /// One pass over `judging` and `covers`: each rule's rows and each cover's kept destinations,
    /// in the order of the rule and of the cover.
    fn judged_with(
        &self,
        cx: Cx<'_>,
        judging: &[Judging],
        covers: &[Covering],
    ) -> (Vec<JudgedRows>, Vec<Vec<Kept>>) {
        let link = cx.link;
        let offers = self.offers_for(link, judging);
        for conflict in offers.iter().flat_map(|offers| &offers.met) {
            cx.met.meet(conflict.clone());
        }
        let found = self.pass(cx, judging, covers, offers);
        Self::ordered(link, judging, covers, found, false)
    }

    fn ordered(
        link: &Link,
        judging: &[Judging],
        covers: &[Covering],
        found: Found,
        folded: bool,
    ) -> (Vec<JudgedRows>, Vec<Vec<Kept>>) {
        let rows = judging
            .iter()
            .zip(found.rows)
            .map(|(one, rows)| {
                Self::finish(link, one, rows, folded).map(|rows| (rows, one.rule.offered))
            })
            .collect();
        let kept = covers
            .iter()
            .zip(found.kept)
            .map(|(one, kept)| one.in_order(link, kept))
            .collect();
        (rows, kept)
    }

    /// Every export's offers, gathered once when a rule of the pass asks for offers.
    fn offers_for(&self, link: &Link, judging: &[Judging]) -> Option<&Offers> {
        if judging.iter().all(|one| one.rule.offered.is_none()) {
            return None;
        }
        if self.offers.get().is_none() {
            let inputs = self
                .export_inputs
                .get_or_init(|| super::ExportInputs::read(self, link));
            let _ = self.offers.set(Offers::read(self, link, inputs));
        }
        self.offers.get()
    }

    /// Each rule's rows and each cover's kept destinations over the union of their edges, in id
    /// order, chunk by chunk on the pool.
    fn pass(
        &self,
        cx: Cx<'_>,
        judging: &[Judging],
        covers: &[Covering],
        offers: Option<&Offers>,
    ) -> Found {
        // Rules and covers with the same kinds share one list; copy each shared list once.
        let mut lists: Vec<&[u32]> = Vec::new();
        for ids in judging
            .iter()
            .map(|one| one.ids)
            .chain(covers.iter().map(|one| one.ids))
        {
            if !lists.iter().any(|seen| std::ptr::eq(*seen, ids)) {
                lists.push(ids);
            }
        }
        let mut union: Vec<u32> = lists.concat();
        union.sort_unstable();
        union.dedup();
        union.shrink_to_fit();
        let chunks: Vec<Found> = self.pool.install(|| {
            union
                .par_chunks(CHUNK)
                .map(|chunk| {
                    let mut rule_ids: Vec<&[u32]> =
                        judging.iter().map(|one| within(one.ids, chunk)).collect();
                    let mut cover_ids: Vec<&[u32]> =
                        covers.iter().map(|one| within(one.ids, chunk)).collect();
                    let mut found = Found::new(judging, covers);
                    let mut buffers = Buffers::default();
                    for &id in chunk {
                        let mut ends = Ends::new(cx, id, &mut buffers);
                        for (at, one) in judging.iter().enumerate() {
                            if next_is(&mut rule_ids[at], id) {
                                self.judge_edge(one.rule, offers, &mut ends, &mut found.rows[at]);
                            }
                        }
                        for (at, one) in covers.iter().enumerate() {
                            if next_is(&mut cover_ids[at], id) {
                                kept_at(one.cover, &mut ends, &mut found.kept[at]);
                            }
                        }
                    }
                    found
                })
                .collect()
        });
        let mut out = Found::new(judging, covers);
        for chunk in chunks {
            for (rows, found) in out.rows.iter_mut().zip(chunk.rows) {
                rows.extend(found);
            }
            for (kept, found) in out.kept.iter_mut().zip(chunk.kept) {
                kept.extend(found);
            }
        }
        out
    }

    /// The rows rule `rule` gives at one edge: every destination it does not judge clean.
    fn judge_edge<'a>(
        &self,
        rule: &'a Judged,
        offers: Option<&Offers>,
        ends: &mut Ends<'a, '_>,
        out: &mut Vec<Row>,
    ) {
        let (cx, id, src) = (ends.cx, ends.id, ends.src);
        let envs = ends.envs(rule.edges.role);
        self.touch_sources(&cx, &rule.edges, id, src, envs.is_empty());
        let mut offer: Option<Option<String>> = None;
        for (target, env) in envs.iter().enumerate() {
            let mut env = *env;
            if let Verdict::UseShape(use_shape) = &rule.verdict {
                env.shape = use_shape.shape(&cx, id);
            }
            let judgment = decide(rule, &env);
            if judgment == Judgment::Clean {
                continue;
            }
            let identity = rule.identity.of(judgment, &env);
            let unknown = rule.unknown_refs.text(judgment, &env);
            let mut words = Words::of(&env, unknown);
            if let Some(offers) = offers.filter(|_| rule.offered.is_some()) {
                words
                    .offer
                    .clone_from(offer.get_or_insert_with(|| offers.of(cx, id, src)));
            }
            if rule.origins {
                words.origin = origins_of(&cx, id);
            }
            out.push(Row {
                edge: id,
                target: target as u32,
                judgment,
                identity,
                src_module: src.module.unwrap_or_default(),
                dst_module: env.dst.module,
                words,
            });
        }
    }

    /// One rule's rows from the pass, with the uses judged at their import, in rule order, and an
    /// edge inventory's first destination with each identity.
    fn finish(
        link: &Link,
        judging: &Judging,
        rows: Vec<Row>,
        folded: bool,
    ) -> Result<Vec<Row>, String> {
        let rule = judging.rule;
        // `offered` reads the rows after `uses_at_import`, so an import row carries the offer a
        // use judged at it handed on.
        let rows = if rule.uses_at_import && !folded {
            uses_at_import(link, rows)
        } else {
            rows
        };
        let rows = Self::in_rule_order(link, judging.id, &rule.edges, rows, |row| row.edge)?;
        if !matches!(rule.verdict, Verdict::Inventory) {
            return Ok(rows);
        }
        let mut seen: FxHashSet<Vec<String>> = FxHashSet::default();
        Ok(rows
            .into_iter()
            .filter(|row| row.judgment != Judgment::Violation || seen.insert(row.identity.clone()))
            .collect())
    }
}

/// The part of `ids` (in id order) that falls within `chunk` (in id order, not empty).
fn within<'i>(ids: &'i [u32], chunk: &[u32]) -> &'i [u32] {
    let (first, last) = (chunk[0], chunk[chunk.len() - 1]);
    let start = ids.partition_point(|&id| id < first);
    let end = ids.partition_point(|&id| id <= last);
    &ids[start..end]
}

/// Whether `id` is the next of `ids`, which then moves past it.
fn next_is(ids: &mut &[u32], id: u32) -> bool {
    match ids.split_first() {
        Some((&next, rest)) if next == id => {
            *ids = rest;
            true
        }
        _ => false,
    }
}
