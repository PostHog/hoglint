//! A source claims a triple at most once. The total counts sources,
//! including independent pack contributions in the same module.
use super::{FxHashMap, FxHashSet, Journal, Link, Load, Sid, pack, unpack};
use crate::link::paths::longest_prefix;
use crate::link::rules::delta::pages::{Ordered, ordered_map, ordered_set, token};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

pub type Triple = (String, String, String, u8);
type Owner = (String, bool);
type Updates = FxHashMap<Owner, FxHashSet<Triple>>;
#[derive(Default, Serialize, Deserialize)]
struct Claims {
    #[serde(serialize_with = "ordered_set")]
    triples: FxHashSet<Triple>,
    prefixes: Vec<u64>,
}
type Page = FxHashMap<Owner, Claims>;
type InputMaps = (Labels, Labels);
type Selection = FxHashSet<Owner>;
pub type Labels = HashMap<String, Option<String>>;
const N: u32 = 128;
fn page(owner: &Owner) -> u32 {
    token(&owner.0) as u32 % N
}

#[derive(Default, Serialize, Deserialize)]
struct Totals {
    tree: String,
    groups: Vec<u8>,
    #[serde(serialize_with = "ordered_map")]
    counts: FxHashMap<Triple, u32>,
}

#[derive(Default)]
pub struct Patch {
    pub writes: Vec<(u32, Vec<u8>)>,
    pub rows: Vec<Triple>,
    pub visited: usize,
    pub rebuilt: bool,
}

#[derive(Default)]
pub(super) struct Inputs(FxHashMap<Sid, Vec<(Sid, u8, Sid, Sid)>>);
impl Inputs {
    pub(super) fn take(&mut self, link: &Link, m: Sid, id: u32) {
        let e = &link.edges;
        let rows = self.0.entry(m).or_default();
        for t in e.targets_of(id) {
            rows.push((e.kind_of(id), e.ctx_of(id), t.m, t.s));
        }
    }
}
type Probes<'a> = (Option<&'a str>, Vec<u64>);
struct Groups<'a> {
    link: &'a Link,
    labels: &'a Labels,
    sources: &'a Labels,
    cache: FxHashMap<(Sid, Sid), Probes<'a>>,
    reads: FxHashMap<(Sid, bool), FxHashSet<u64>>,
}
impl<'a> Groups<'a> {
    fn target(&mut self, owner: (Sid, bool), m: Sid, s: Sid) -> Option<&'a str> {
        let it = &self.link.core.it;
        let (label, probes) = self.cache.entry((m, s)).or_insert_with(|| {
            let dotted;
            let name = if it.s(s).is_empty() {
                it.s(m)
            } else {
                dotted = format!("{}.{}", it.s(m), it.s(s));
                &dotted
            };
            resolve(self.labels, name)
        });
        // Even a cached lookup has a new subscriber.
        self.reads
            .entry(owner)
            .or_default()
            .extend(probes.iter().copied());
        *label
    }
    fn claims(
        &mut self,
        owner: Sid,
        source: &str,
        inputs: &[(Sid, u8, Sid, Sid)],
    ) -> FxHashSet<Triple> {
        let mut unique = FxHashSet::default();
        let Some(Some(from)) = self.sources.get(source) else {
            return FxHashSet::default();
        };
        for &(kind, ctx, m, s) in inputs {
            if let Some(to) = self.target((owner, false), m, s)
                && from != to
            {
                unique.insert((to, kind, ctx));
            }
        }
        unique
            .into_iter()
            .map(|(to, k, c)| {
                (
                    from.clone(),
                    to.to_owned(),
                    self.link.core.it.s(k).to_owned(),
                    c,
                )
            })
            .collect()
    }
    fn scan(&mut self, ids: impl Iterator<Item = u32>, patch: &mut Patch) -> Updates {
        let mut rows = FxHashMap::<Owner, FxHashSet<Triple>>::default();
        let link = self.link;
        let it = &link.core.it;
        let mut distinct = FxHashSet::default();
        for id in ids {
            patch.visited += 1;
            let m = link.module_of_edge(id);
            let Some(Some(from)) = self.sources.get(it.s(m)) else {
                continue;
            };
            let e = &link.edges;
            for t in e.targets_of(id) {
                if let Some(to) = self.target((m, id as usize >= e.core_len()), t.m, t.s)
                    && from != to
                {
                    distinct.insert((
                        m,
                        id as usize >= e.core_len(),
                        to,
                        e.kind_of(id),
                        e.ctx_of(id),
                    ));
                }
            }
        }
        for (m, pack, to, k, c) in distinct {
            let name = it.s(m);
            let from = self.sources[name].as_ref().expect("assigned source");
            rows.entry((name.to_owned(), pack)).or_default().insert((
                from.clone(),
                to.to_owned(),
                it.s(k).to_owned(),
                c,
            ));
        }
        rows
    }
}
// Include every failed longer prefix, even if the answer is no label.
// Tokens only select readers. A collision widens the work, never the answer.
fn resolve<'a>(labels: &'a Labels, name: &str) -> (Option<&'a str>, Vec<u64>) {
    let mut probes = Vec::new();
    let found = longest_prefix(name, |head| {
        probes.push(token(head));
        labels.get(head)
    });
    (found.and_then(|(_, value)| value.as_deref()), probes)
}

fn changed<'a>(before: &'a Labels, after: &'a Labels) -> impl Iterator<Item = &'a String> {
    before
        .keys()
        .chain(after.keys())
        .filter(|k| before.get(*k) != after.get(*k))
}

fn subscribers(
    load: Load<'_>,
    labels: &Labels,
    sources: &Labels,
    selected: &mut Selection,
) -> Option<()> {
    let (old, outside) = unpack::<InputMaps>(&load(257)?)?;
    let extra = outside_sources(labels, sources);
    let mut probes = FxHashSet::default();
    for name in changed(&old, labels).chain(changed(&outside, &extra)) {
        probes.insert(token(name));
        for packs in [false, true] {
            selected.insert((name.clone(), packs));
        }
    }
    // Subscription lists are aligned with the claim shards. Relisting
    // reads those lists, never the candidate bodies of unrelated writers.
    for i in 0..N {
        let entries = unpack::<Page>(&load(i)?)?;
        for (owner, claim) in entries {
            if claim.prefixes.iter().any(|key| probes.contains(key)) {
                selected.insert(owner);
            }
        }
    }
    Some(())
}
fn outside_sources(labels: &Labels, sources: &Labels) -> Labels {
    sources
        .iter()
        .filter(|(k, _)| !labels.contains_key(*k))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect()
}

impl Journal {
    pub fn source_names(link: &Link) -> Vec<String> {
        link.index
            .source_lists()
            .map(|(m, _)| m)
            .collect::<FxHashSet<_>>()
            .into_iter()
            .map(|m| link.core.it.s(m).to_owned())
            .collect()
    }

    #[expect(
        clippy::too_many_lines,
        reason = "one atomic update of claims and their prefix subscriptions"
    )]
    pub fn triples(
        &self,
        link: &Link,
        labels: &Labels,
        sources: &Labels,
        stamp: Vec<u8>,
        load: Load<'_>,
    ) -> Result<Patch, String> {
        let mut groups = Groups {
            link,
            labels,
            sources,
            cache: FxHashMap::default(),
            reads: FxHashMap::default(),
        };
        let mut patch = Patch::default();
        let mut totals: Totals = load(256).as_deref().and_then(unpack).unwrap_or_default();
        let mut pages = FxHashMap::<u32, Page>::default();
        let mut update = Updates::default();
        let mut selected: Selection = self
            .changes
            .iter()
            .filter(|(k, _, _)| k.starts_with(['c', 'p']))
            .map(|(k, _, _)| (k[1..].to_owned(), k.starts_with('p')))
            .collect();
        let mut valid = self.valid && !self.parent.is_empty() && totals.tree == self.parent;
        if valid && totals.groups != stamp {
            valid = subscribers(load, labels, sources, &mut selected).is_some();
        }
        if valid {
            for owner in selected {
                let (name, packs) = (&owner.0, owner.1);
                let bucket = page(&owner);
                if let std::collections::hash_map::Entry::Vacant(slot) = pages.entry(bucket) {
                    let Some(old) = load(bucket).as_deref().and_then(unpack) else {
                        valid = false;
                        break;
                    };
                    slot.insert(old);
                }
                let mut claims = FxHashSet::default();
                if let Some(m) = link.core.it.get(name) {
                    if !packs && let Some(inputs) = self.triple_inputs.0.get(&m) {
                        claims = groups.claims(m, name, inputs);
                    } else {
                        let ids = link
                            .index
                            .source_rows(m)
                            .into_iter()
                            .filter(|&id| (id as usize >= link.edges.core_len()) == packs);
                        claims = groups
                            .scan(ids, &mut patch)
                            .remove(&owner)
                            .unwrap_or_default();
                    }
                }
                update.insert(owner, claims);
            }
        }
        if !valid {
            patch.rebuilt = true;
            pages = (0..N).map(|id| (id, Page::default())).collect();
            totals.counts.clear();
            groups.reads.clear();
            update = groups.scan(0..link.edges.len() as u32, &mut patch);
        }
        // A writer without a positive triple can still depend on a miss.
        for &(m, packs) in groups.reads.keys() {
            update
                .entry((link.core.it.s(m).to_owned(), packs))
                .or_default();
        }
        for (owner, current) in update {
            let entries = pages.get_mut(&page(&owner)).expect("loaded claims");
            for k in entries.remove(&owner).unwrap_or_default().triples {
                let n = totals.counts.get_mut(&k).ok_or("lost triple count")?;
                *n -= 1;
                if *n == 0 {
                    totals.counts.remove(&k);
                }
            }
            let mut prefixes: Vec<_> = link
                .core
                .it
                .get(&owner.0)
                .and_then(|m| groups.reads.remove(&(m, owner.1)))
                .unwrap_or_default()
                .into_iter()
                .collect();
            prefixes.sort_unstable();
            if !current.is_empty() || !prefixes.is_empty() {
                for k in &current {
                    *totals.counts.entry(k.clone()).or_default() += 1;
                }
                entries.insert(
                    owner,
                    Claims {
                        triples: current,
                        prefixes,
                    },
                );
            }
        }
        if !valid || totals.groups != stamp {
            patch.writes.push((
                257,
                pack(&(Ordered(labels), Ordered(&outside_sources(labels, sources))))?,
            ));
        }
        totals.groups = stamp;
        totals.tree.clone_from(&self.tree);
        for (id, entries) in pages {
            patch.writes.push((id, pack(&Ordered(&entries))?));
        }
        patch.writes.push((256, pack(&totals)?));
        patch.rows = totals.counts.into_keys().collect();
        Ok(patch)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn longer_miss_and_unlabeled_shadow() {
        let mut labels = Labels::from([("a".into(), Some("base".into()))]);
        let (found, keys) = resolve(&labels, "a.b.c");
        assert_eq!(found, Some("base"));
        assert_eq!(keys, [token("a.b.c"), token("a.b"), token("a")]);
        labels.insert("a.b".into(), None);
        assert_eq!(
            resolve(&labels, "a.b.c"),
            (None, vec![token("a.b.c"), token("a.b")])
        );
        assert_eq!(
            resolve(&labels, "unknown.site"),
            (None, vec![token("unknown.site"), token("unknown")])
        );
    }
}
