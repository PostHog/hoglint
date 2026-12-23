//! The search of a reach rule: from each selected start module, breadth first through the edges
//! the rule follows, with each hop's selection and each (start, hop) verdict judged by the
//! evaluator. Hops are taken in a fixed order (`Hops`), so a start reports the same targets
//! through the same witness paths in every run.

use super::conflicts::Met;
use super::env::{Cx, Endpoint, Env};
use super::staged::truth;
use super::value::Truth;
use super::{Judgment, Named, Reach, RuleKind, Rules};
use crate::link::Link;
use crate::link::intern::Sid;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::VecDeque;

/// One destination of one edge the rule may follow.
struct Hop<'a> {
    edge: u32,
    target: u32,
    dst: Endpoint<'a>,
    selected: Truth,
}

/// A step of a witness path: an edge and the place of the destination followed.
pub type Step = (u32, u32);

/// What the search found, in the order it finds it. A hop's row holds what its message names,
/// seen from the start module.
#[derive(PartialEq, Eq)]
pub enum Found {
    /// A start module whose `from` is unknown: the rule cannot tell whether to search from it.
    UnknownStart { module: Sid },
    /// A hop whose destination did not resolve.
    Unresolved {
        source: Sid,
        step: Step,
        named: Named,
    },
    /// A hop the rule cannot tell whether to follow.
    Unknown {
        source: Sid,
        step: Step,
        named: Named,
    },
    /// A denied target, first reached along `path` from the start.
    Denied {
        source: Sid,
        path: Vec<Step>,
        verdict: Truth,
        named: Named,
    },
}

/// The hops out of each module, made when a search first reads them: the module's candidate
/// edges kind by kind in graph order, each destination the selection does not rule out, stably
/// sorted by destination module, symbol and surface.
struct Hops<'a> {
    cx: Cx<'a>,
    rule: &'a Reach,
    ids: FxHashMap<Sid, Vec<u32>>,
    /// The modules with an edge of the rule's kinds, seen by the rule or not.
    sources: FxHashSet<Sid>,
    made: FxHashMap<Sid, Vec<Hop<'a>>>,
}

impl<'a> Hops<'a> {
    fn of(&mut self, module: Sid) -> &[Hop<'a>] {
        if !self.made.contains_key(&module) {
            let hops = self.make(module);
            self.made.insert(module, hops);
        }
        &self.made[&module]
    }

    fn make(&self, module: Sid) -> Vec<Hop<'a>> {
        let cx = self.cx;
        let rules = cx.rules;
        let edges = &self.rule.edges;
        if rules.touch && edges.staged.src_module_level && self.sources.contains(&module) {
            Rules::read_source(&cx, edges, module);
        }
        let mut out = Vec::new();
        let mut dsts = Vec::with_capacity(2);
        for &id in self.ids.get(&module).map_or(&[][..], Vec::as_slice) {
            let src = cx.src_endpoint(id);
            cx.dst_endpoints(id, edges.role, &mut dsts);
            for (target, dst) in dsts.iter().enumerate() {
                let env = Env::new(cx, Some(id), src, *dst);
                let selected = edges.staged.truth(&env);
                if selected != Truth::False {
                    out.push(Hop {
                        edge: id,
                        target: target as u32,
                        dst: *dst,
                        selected,
                    });
                }
            }
        }
        out.sort_by_cached_key(|hop| {
            (
                hop.dst
                    .module
                    .map_or("", |module| cx.text(module))
                    .to_string(),
                cx.symbol_text(hop.dst.symbol)
                    .unwrap_or_default()
                    .into_owned(),
                cx.text(cx.link.edges.surface_of(hop.edge)).to_string(),
            )
        });
        out
    }
}

impl Rules {
    /// The search of reach rule `index` from each start module, in module name order.
    pub fn reach_from(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        prepared: Option<&mut super::Prepared>,
    ) -> Result<Vec<Found>, String> {
        if let Some(p) = prepared {
            p.check_made_by(self.id)?;
            if let Some(saved) = &mut p.relations
                && let Some(parts) = saved.hops.remove(&index)
                && let RuleKind::Reach(rule) = &self.rules[index].kind
            {
                let out = Self::read_reach(self.cx(link, met)?, rule, &parts, saved.slots);
                return Ok(out);
            }
        }
        self.reach(link, met, index)
    }

    pub fn reach(&self, link: &Link, met: &Met, index: usize) -> Result<Vec<Found>, String> {
        let cx = self.cx(link, met)?;
        let (_, rule) = self.rule_as(index, "reach", |kind| match kind {
            RuleKind::Reach(found) => Some(found),
            _ => None,
        })?;
        let (starts, mut hops) = Self::adjacency(cx, rule);
        let mut out = Vec::new();
        for module in starts {
            let truth = Self::start_truth(&cx, rule, module);
            if truth == Truth::False || hops.of(module).is_empty() {
                continue;
            }
            match truth {
                Truth::Unknown => out.push(Found::UnknownStart { module }),
                _ => Self::search(&cx, rule, &mut hops, module, &mut out),
            }
        }
        Ok(out)
    }

    fn adjacency<'a>(cx: Cx<'a>, rule: &'a Reach) -> (Vec<Sid>, Hops<'a>) {
        let link = cx.link;
        let kinds = Self::kind_sids(link, &rule.edges);
        let mut starts: Vec<Sid> = Vec::new();
        let mut ids: FxHashMap<Sid, Vec<u32>> = FxHashMap::default();
        for &kind in &kinds {
            starts.extend(link.source_modules(kind));
            for id in link.candidates(&[kind], rule.edges.include, rule.edges.exclude) {
                ids.entry(link.module_of_edge(id)).or_default().push(id);
            }
        }
        let it = &link.core.it;
        starts.sort_by(|a, b| it.s(*a).cmp(it.s(*b)));
        starts.dedup();
        let hops = Hops {
            cx,
            rule,
            ids,
            sources: starts.iter().copied().collect(),
            made: FxHashMap::default(),
        };
        (starts, hops)
    }

    /// Whether the rule searches from a module: its `from`, read of the module alone.
    fn start_truth(cx: &Cx, rule: &Reach, module: Sid) -> Truth {
        let Some(start) = &rule.start else {
            return Truth::True;
        };
        truth(start, &cx.module_env(module))
    }

    /// The search from one start module.
    fn search<'a>(
        cx: &Cx<'a>,
        rule: &Reach,
        hops: &mut Hops<'a>,
        source: Sid,
        out: &mut Vec<Found>,
    ) {
        let origin = cx.module_endpoint(source);
        let mut parents: FxHashMap<Sid, Option<(Sid, Step)>> = FxHashMap::default();
        parents.insert(source, None);
        let mut queue = VecDeque::from([source]);
        let mut reported: FxHashSet<String> = FxHashSet::default();
        while let Some(module) = queue.pop_front() {
            for hop in hops.of(module) {
                let step = (hop.edge, hop.target);
                let env = Env::new(*cx, Some(hop.edge), origin, hop.dst);
                if hop.dst.unresolved {
                    let named = Named::of(rule.identity.of(Judgment::Unresolved, &env), &env);
                    out.push(Found::Unresolved {
                        source,
                        step,
                        named,
                    });
                    continue;
                }
                if hop.selected == Truth::Unknown {
                    let named = Named::of(Vec::new(), &env);
                    out.push(Found::Unknown {
                        source,
                        step,
                        named,
                    });
                    continue;
                }
                let verdict = rule
                    .deny
                    .as_ref()
                    .map_or(Truth::False, |deny| truth(deny, &env));
                let excused = rule
                    .unless
                    .as_ref()
                    .is_some_and(|unless| truth(unless, &env) == Truth::True);
                let denied = verdict != Truth::False && !excused;
                if denied {
                    let target = match cx
                        .symbol_text(hop.dst.symbol)
                        .filter(|symbol| !symbol.is_empty())
                    {
                        Some(symbol) => symbol.into_owned(),
                        None => hop
                            .dst
                            .module
                            .map_or(String::new(), |module| cx.text(module).to_string()),
                    };
                    if reported.insert(target) {
                        let mut path = vec![step];
                        let mut back = parents.get(&module).copied().flatten();
                        while let Some((previous, step)) = back {
                            path.push(step);
                            back = parents.get(&previous).copied().flatten();
                        }
                        path.reverse();
                        let judgment = if verdict == Truth::Unknown {
                            Judgment::UnknownViolation
                        } else {
                            Judgment::Violation
                        };
                        out.push(Found::Denied {
                            source,
                            path,
                            verdict,
                            named: Named::of(rule.identity.of(judgment, &env), &env),
                        });
                    }
                }
                // A denied module is entered only with `through_denied`, never because a second
                // hop names it.
                if denied && !rule.through_denied {
                    continue;
                }
                let Some(next) = hop.dst.module.filter(|_| hop.dst.external.is_none()) else {
                    continue;
                };
                if parents.contains_key(&next) {
                    continue;
                }
                parents.insert(next, Some((module, step)));
                queue.push_back(next);
            }
        }
    }
}

// Preserve search order and judge source-dependent clauses against the
// actual start, even several hops away. Only static verdicts can be stored.
impl Rules {
    pub(super) fn reach_parts(
        cx: Cx,
        rule: &Reach,
        selected: &FxHashSet<String>,
        slot: &dyn Fn(&str) -> Option<u32>,
    ) -> Vec<super::columns::Part> {
        use super::columns::Column;
        use super::selector::Ref;
        let link = cx.link;
        let dynamic = [&rule.deny, &rule.unless]
            .into_iter()
            .flatten()
            .any(|n| n.reads(|r| matches!(r, Ref::Src(_))));

        let kinds = Self::kind_sids(link, &rule.edges);
        let mut parts = Vec::new();
        let mut hops = Hops {
            cx,
            rule,
            ids: FxHashMap::default(),
            sources: FxHashSet::default(),
            made: FxHashMap::default(),
        };
        for name in selected {
            let Some(i) = slot(name) else {
                continue;
            };
            let Some(m) = link.core.it.get(name) else {
                continue;
            };
            let mut ids = Vec::new();
            let mut present = false;
            for &k in &kinds {
                let rows = link.ids_from(k, m);
                present |= !rows.is_empty();
                for &edge in rows {
                    if !link.sees(edge, rule.edges.include, rule.edges.exclude) {
                        continue;
                    }
                    ids.push(edge);
                }
            }
            if !present {
                continue;
            }
            hops.ids.insert(m, ids);
            hops.sources.insert(m);
            let mut data = Column::default();
            data.append(&[Self::start_truth(&cx, rule, m) as u32]);
            for h in &hops.make(m) {
                let next = h
                    .dst
                    .module
                    .filter(|_| h.dst.external.is_none())
                    .and_then(|v| slot(cx.text(v)))
                    .unwrap_or(u32::MAX);
                let kind = link.edges.kind_of(h.edge);
                let rank = kinds.iter().position(|&k| k == kind).expect("known kind") as u32;
                let local = link
                    .ids_from(kind, m)
                    .binary_search(&h.edge)
                    .expect("known edge") as u32;
                let code = if h.dst.unresolved {
                    3
                } else if h.selected == Truth::Unknown {
                    4
                } else if dynamic {
                    5
                } else {
                    hop_verdict(
                        rule,
                        &Env::new(cx, Some(h.edge), cx.module_endpoint(m), h.dst),
                    )
                };

                data.append(&[rank, h.target, next, local, code]);
            }
            hops.ids.remove(&m);
            parts.push((i, name.clone(), data.0));
        }
        parts.sort_unstable_by(|a, b| a.1.cmp(&b.1));
        parts
    }

    #[expect(
        clippy::too_many_lines,
        reason = "one breadth-first loop owns the ordered parent and witness state"
    )]
    pub(super) fn read_reach(
        cx: Cx,
        rule: &Reach,
        parts: &[super::columns::Part],
        size: usize,
    ) -> Vec<Found> {
        let kinds = Self::kind_sids(cx.link, &rule.edges);
        let mut table = vec![None; size];
        for (index, name, bytes) in parts {
            table[*index as usize] = Some((name.as_str(), bytes.as_slice()));
        }
        let edge = |module: u32, pos: u32| {
            let (name, bytes) = table[module as usize].expect("hop source");
            let m = cx.link.core.it.get(name).expect("hop module");
            let col = super::columns::View(bytes);
            let kind = kinds[col.at(pos) as usize];
            (
                cx.link.ids_from(kind, m)[col.at(pos + 3) as usize],
                col.at(pos + 1),
            )
        };
        let mut out = Vec::new();
        let mut queue = VecDeque::new();
        let mut parents = vec![(u32::MAX, 0, 0); size];
        let mut reported = FxHashSet::default();
        let mut dsts = Vec::new();
        for &(root, _, _) in parts {
            let (name, bytes) = table[root as usize].expect("start");
            let from = super::columns::View(bytes).at(0);
            if from == 0 || bytes.len() == 4 {
                continue;
            }
            let source = cx.link.core.it.get(name).expect("start module");
            if from == 2 {
                out.push(Found::UnknownStart { module: source });
                continue;
            }
            reported.clear();
            parents[root as usize] = (root, root, 0);
            queue.push_back(root);
            let origin = cx.module_endpoint(source);
            while let Some(m) = queue.pop_front() {
                let Some((_, bytes)) = table[m as usize] else {
                    continue;
                };
                let col = super::columns::View(bytes);
                for pos in (1..bytes.len() as u32 / 4).step_by(5) {
                    let step = || edge(m, pos);
                    let next = col.at(pos + 2);
                    let mut code = col.at(pos + 4);
                    if code == 5 {
                        let step = step();
                        cx.dst_endpoints(step.0, rule.edges.role, &mut dsts);
                        code = hop_verdict(
                            rule,
                            &Env::new(cx, Some(step.0), origin, dsts[step.1 as usize]),
                        );
                    }
                    if code != 0 {
                        let step = step();
                        cx.dst_endpoints(step.0, rule.edges.role, &mut dsts);
                        let env = Env::new(cx, Some(step.0), origin, dsts[step.1 as usize]);
                        let unique = code >= 3
                            || reported.insert(
                                cx.symbol_text(env.dst.symbol)
                                    .filter(|s| !s.is_empty())
                                    .map_or_else(
                                        || {
                                            env.dst
                                                .module
                                                .map_or(String::new(), |m| cx.text(m).to_owned())
                                        },
                                        std::borrow::Cow::into_owned,
                                    ),
                            );
                        let named = |why| Named::of(rule.identity.of(why, &env), &env);
                        if unique {
                            match code {
                                3 => out.push(Found::Unresolved {
                                    source,
                                    step,
                                    named: named(Judgment::Unresolved),
                                }),
                                4 => out.push(Found::Unknown {
                                    source,
                                    step,
                                    named: Named::of(Vec::new(), &env),
                                }),
                                _ => {
                                    let mut path = vec![step];
                                    let mut back = m;
                                    while back != root {
                                        let (_, prev, p) = parents[back as usize];
                                        path.push(edge(prev, p));
                                        back = prev;
                                    }
                                    path.reverse();
                                    let (verdict, why) = if code == 2 {
                                        (Truth::Unknown, Judgment::UnknownViolation)
                                    } else {
                                        (Truth::True, Judgment::Violation)
                                    };
                                    out.push(Found::Denied {
                                        source,
                                        path,
                                        verdict,
                                        named: named(why),
                                    });
                                }
                            }
                        }
                    }
                    if code >= 3 || code != 0 && !rule.through_denied || next == u32::MAX {
                        continue;
                    }
                    if parents[next as usize].0 != root {
                        parents[next as usize] = (root, m, pos);
                        queue.push_back(next);
                    }
                }
            }
        }

        out
    }
}

fn hop_verdict(rule: &Reach, env: &Env) -> u32 {
    if rule
        .unless
        .as_ref()
        .is_some_and(|n| truth(n, env) == Truth::True)
    {
        return 0;
    }
    rule.deny.as_ref().map_or(Truth::False, |n| truth(n, env)) as u32
}
