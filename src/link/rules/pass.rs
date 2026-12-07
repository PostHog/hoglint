//! The shared pass over the edges: every edge that a judged rule reads is read once, its source
//! and the destinations of each role it is read in, and then judged by each rule that reads it.
//!
//! A rule's rows come out as its own pass over its candidates gives them: grouped by edge in id
//! order, an edge's destinations in order. What follows per rule (`uses_at_import`, rule order,
//! an inventory's first identity) reads only the rule's own rows.

use super::env::{Cx, Endpoint, Env, Role};
use super::offers::Offers;
use super::{
    CHUNK, Judged, Judgment, Row, RuleKind, Rules, Verdict, Words, decide, keeps, origins_of,
    uses_at_import,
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

/// One edge as the pass reads it: its source, and per role its environments, made the first time
/// a rule of that role reads the edge.
struct Ends<'a> {
    cx: Cx<'a>,
    id: u32,
    src: Endpoint<'a>,
    envs: [Option<Vec<Env<'a>>>; 3],
}

impl<'a> Ends<'a> {
    fn new(cx: Cx<'a>, id: u32) -> Ends<'a> {
        Ends {
            cx,
            id,
            src: cx.src_endpoint(id),
            envs: [None, None, None],
        }
    }

    /// The environment of each destination of the edge as `role` reads its destinations.
    fn envs(&mut self, role: Role) -> &[Env<'a>] {
        let (cx, id, src) = (self.cx, self.id, self.src);
        self.envs[role as usize].get_or_insert_with(|| {
            let mut dsts = Vec::with_capacity(2);
            cx.dst_endpoints(id, role, &mut dsts);
            dsts.into_iter()
                .map(|dst| Env::new(cx, Some(id), src, dst))
                .collect()
        })
    }
}

impl Rules {
    /// The rows of rule `index` as `judge` gives them, before `offered` keeps some, and the
    /// rule's `offered`. With `near`, only the edges of that edge's module are judged: every input
    /// of a row's offer lies there (`uses_at_import` reads one module).
    pub(super) fn judged(&self, link: &mut Link, index: usize, near: Option<u32>) -> JudgedRows {
        let mut candidates = Candidates::default();
        let picked = [self.pick(link, index, near, &mut candidates)?];
        self.judged_with(link, &Judging::of(&picked, &candidates))
            .pop()
            .unwrap_or_else(|| Err(format!("no rule {index} in the plan")))
    }

    /// Judges every rule of `indices` planned `judge` in one pass over their edges, and holds
    /// each one's rows until `judge` asks for them: the rules a run is about to run.
    pub fn prepare(&self, link: &mut Link, indices: &[usize]) {
        let mut candidates = Candidates::default();
        let mut picked = Vec::new();
        let mut judged = Vec::new();
        for &index in indices {
            let Some(rule) = self.rules.get(index) else {
                continue;
            };
            if !matches!(rule.kind, RuleKind::Judge(_)) {
                continue;
            }
            if let Ok(found) = self.pick(link, index, None, &mut candidates) {
                picked.push(found);
                judged.push(index);
            }
        }
        let rows = self.judged_with(link, &Judging::of(&picked, &candidates));
        let mut held = self
            .prepared
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        for (index, rows) in judged.into_iter().zip(rows) {
            held.rows.insert(index, Self::kept_rows(rows));
        }
    }

    /// The rows `prepare` held for judged rule `index`, if it holds them.
    pub(super) fn prepared_rows(&self, index: usize) -> Option<Result<Vec<Row>, String>> {
        self.prepared
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .rows
            .remove(&index)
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
        link: &mut Link,
        index: usize,
        near: Option<u32>,
        candidates: &mut Candidates<'r>,
    ) -> Result<Picked<'r>, String> {
        let (id, rule) = self.rule_as(index, "judge", |kind| match kind {
            RuleKind::Judge(found) => Some(found),
            _ => None,
        })?;
        let edges = &rule.edges;
        self.read_sources(link, edges);
        let key = (edges.kinds.as_slice(), edges.include, edges.exclude);
        let all = candidates
            .entry(key)
            .or_insert_with(|| Self::candidates(link, edges));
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

    /// One pass over `judging`: each rule's rows, in the rule's order.
    fn judged_with(&self, link: &mut Link, judging: &[Judging]) -> Vec<JudgedRows> {
        let offers = self.offers_for(link, judging);
        let found = self.pass(link, judging, offers);
        judging
            .iter()
            .zip(found)
            .map(|(one, rows)| Self::finish(link, one, rows).map(|rows| (rows, one.rule.offered)))
            .collect()
    }

    /// Every export's offers, gathered once when a rule of the pass asks for offers.
    fn offers_for(&self, link: &mut Link, judging: &[Judging]) -> Option<&Offers> {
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

    /// Each rule's rows over the union of the rules' edges, in id order, chunk by chunk on the
    /// pool.
    fn pass(&self, link: &Link, judging: &[Judging], offers: Option<&Offers>) -> Vec<Vec<Row>> {
        let mut union: Vec<u32> = judging
            .iter()
            .flat_map(|one| one.ids.iter().copied())
            .collect();
        union.sort_unstable();
        union.dedup();
        let cx = Cx { link, rules: self };
        let chunks: Vec<Vec<Vec<Row>>> = self.pool.install(|| {
            union
                .par_chunks(CHUNK)
                .map(|chunk| {
                    let mut rule_ids: Vec<&[u32]> =
                        judging.iter().map(|one| within(one.ids, chunk)).collect();
                    let mut rows: Vec<Vec<Row>> = judging.iter().map(|_| Vec::new()).collect();
                    for &id in chunk {
                        let mut ends = Ends::new(cx, id);
                        for (at, one) in judging.iter().enumerate() {
                            if next_is(&mut rule_ids[at], id) {
                                self.judge_edge(one.rule, offers, &mut ends, &mut rows[at]);
                            }
                        }
                    }
                    rows
                })
                .collect()
        });
        let mut out: Vec<Vec<Row>> = judging.iter().map(|_| Vec::new()).collect();
        for chunk in chunks {
            for (rows, found) in out.iter_mut().zip(chunk) {
                rows.extend(found);
            }
        }
        out
    }

    /// The rows rule `rule` gives at one edge: every destination it does not judge clean.
    fn judge_edge<'a>(
        &self,
        rule: &'a Judged,
        offers: Option<&Offers>,
        ends: &mut Ends<'a>,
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
    fn finish(link: &mut Link, judging: &Judging, rows: Vec<Row>) -> Result<Vec<Row>, String> {
        let rule = judging.rule;
        // `offered` reads the rows after `uses_at_import`, so an import row carries the offer a
        // use judged at it handed on.
        let rows = if rule.uses_at_import {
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
