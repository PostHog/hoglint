//! Frozen writer contributions. Only executed core writers can change under
//! a matching link base. Packs can replace a refinement on a clean writer,
//! so their final ordered output has its own independent contribution.
use super::{
    Link, Met, Rules,
    delta::{
        module_key,
        pages::{Ordered, ordered_map, pack, unpack},
    },
    inputs::{Key, Stamp},
    symbols::{KindSets, SymbolFacts},
};
use crate::link::intern::Sid;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use std::hash::Hash;

pub mod triples;
type Columns = (String, Vec<Vec<super::Cell>>);
type Values = FxHashMap<String, Key>;
pub type Change = (String, Option<Key>, Option<Key>);
pub type Base = (String, String, Vec<String>, Vec<String>);
pub type Load<'a> = &'a dyn Fn(u32) -> Option<Vec<u8>>;

#[derive(Default)]
#[expect(
    clippy::struct_excessive_bools,
    reason = "independent cache hit counters"
)]
pub struct Journal {
    triple_inputs: triples::Inputs,
    tree: String,
    parent: String,
    pub providers_changed: bool,
    pub valid: bool,
    pub writers: (bool, usize, usize),
    pub core_stamps: usize,
    // Snapshot-local only. Selection reads exactly the same endpoint
    // fields before the producer adds its hand-out contribution.
    pub(super) endpoints: FxHashMap<Sid, Key>,
    listed: Vec<String>,
    pub changes: Vec<Change>,
    pub pages: Vec<(u32, Vec<u8>)>,
    pub rebuilt: bool,
    pub columns_built: bool,
    pub origins_built: bool,
    pub(super) dirty: FxHashSet<Sid>,
}

fn edge(link: &Link, id: u32, s: &mut Stamp) {
    let e = &link.edges;
    let it = &link.core.it;
    let (shape, detail) = e.shape_of(id);
    (
        it.s(e.kind_of(id)),
        it.s(e.surface_of(id)),
        e.res_of(id).name(),
        e.ctx_of(id),
        it.s(link.site_of(id).1),
        it.s(shape),
        it.s(detail),
        it.s(e.use_of(id)),
        it.s(e.producer_of(id)),
        e.seen_ctx(id),
        link.path_of_edge(id),
    )
        .hash(s);
    for targets in [e.targets_of(id), e.via_of_id(id)] {
        targets.len().hash(s);
        for t in targets {
            (it.s(t.m), it.s(t.s)).hash(s);
        }
    }
    for &(k, v) in e.attrs_with(id) {
        (it.s(k), it.s(v)).hash(s);
    }
    0_u8.hash(s);
}
fn finish(link: &Link, groups: FxHashMap<Sid, Stamp>) -> Values {
    groups
        .into_iter()
        .map(|(m, s)| (link.core.it.s(m).to_owned(), s.key()))
        .collect()
}

// A pack may regroup identical rows across items. Subscribe to
// that address change even when no selector reads the item.
pub(super) fn origin(link: &Link, id: u32) -> Option<(&str, &str)> {
    let e = &link.edges;
    let pos = id.checked_sub(e.core_len() as u32)?;
    let at = e.pack_runs.partition_point(|run| run.start <= pos);
    let r = e.pack_runs.get(at.checked_sub(1)?)?;
    Some((link.core.it.s(r.pack), link.core.it.s(r.item)))
}

fn packs(link: &Link, threads: usize) -> Result<Values, String> {
    let e = &link.edges;
    let it = &link.core.it;
    // Each digest is ordered within one writer. Group addresses first so
    // disjoint modules can be stamped independently, with bounded workers.
    let mut groups = FxHashMap::<Sid, Vec<u32>>::default();
    for id in e
        .refined
        .keys()
        .copied()
        .filter(|&id| (id as usize) < e.core_len())
        .chain(e.core_len() as u32..e.len() as u32)
    {
        groups.entry(link.module_of_edge(id)).or_default().push(id);
    }
    let one = |(m, mut ids): (Sid, Vec<u32>)| {
        let mut s = Stamp::default();
        ids.sort_unstable();
        for id in ids {
            if id as usize >= e.core_len() {
                origin(link, id).hash(&mut s);
                edge(link, id, &mut s);
                continue;
            }
            let kind = e.kind_of(id);
            let pos = link
                .ids_from(kind, m)
                .binary_search(&id)
                .expect("frozen index");
            let r = &e.refined[&id];
            (
                it.s(kind),
                pos,
                it.s(r.shape),
                it.s(r.shape_detail),
                r.attrs.len(),
            )
                .hash(&mut s);
            for &(k, v) in &r.attrs {
                (it.s(k), it.s(v)).hash(&mut s);
            }
        }
        (it.s(m).to_owned(), s.key())
    };
    if groups.len() < 512 || threads == 1 {
        return Ok(groups.into_iter().map(one).collect());
    }
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(threads)
        .build()
        .map_err(|e| e.to_string())?;
    Ok(pool.install(|| groups.into_par_iter().map(one).collect()))
}

// Only a declaration, ancestry edge or decorator can change the derived
// symbol tables. Use names throughout, never snapshot-local integer ids.
fn writers(
    link: &Link,
    dirty: Option<&FxHashSet<Sid>>,
    inputs: &mut triples::Inputs,
    stamped: &mut usize,
) -> (Values, Values) {
    let it = &link.core.it;
    let mut rows = FxHashMap::<Sid, Stamp>::default();
    let mut shapes = FxHashMap::<Sid, Stamp>::default();
    let stamp = |i: usize| {
        let (name, kind, file) = link.symbols.order[i];
        if let Some(&scope) = link.scope_of_file.get(&file) {
            let m = link.scopes[scope as usize].module;
            (it.s(name), kind).hash(shapes.entry(m).or_default());
        }
    };
    if let Some(selected) = dirty {
        let mut positions: Vec<_> = link
            .scopes
            .iter()
            .filter(|s| selected.contains(&s.module))
            .filter_map(|s| link.symbols.by_file.get(&s.file))
            .flatten()
            .copied()
            .collect();
        positions.sort_unstable();
        positions.dedup();
        positions.into_iter().for_each(stamp);
    } else {
        (0..link.symbols.order.len()).for_each(stamp);
    }
    if let Some(selected) = dirty {
        for &m in selected {
            for id in link
                .index
                .source_rows(m)
                .into_iter()
                .take_while(|&id| (id as usize) < link.edges.core_len())
            {
                edge(link, id, rows.entry(m).or_default());
                *stamped += 1;
                inputs.take(link, m, id);
                if matches!(it.s(link.edges.kind_of(id)), "inherit" | "decorate") {
                    edge(link, id, shapes.entry(m).or_default());
                }
            }
        }
    } else {
        // Cold selection already fingerprints every source. Record presence
        // with the empty stamp so the first edit or deletion selects the
        // writer conservatively. Subsequent edits compare exact stamps.
        let mut structural = FxHashMap::<Sid, Vec<u32>>::default();
        for (m, ids) in link.index.source_lists() {
            let Some(&first) = ids
                .first()
                .filter(|&&id| (id as usize) < link.edges.core_len())
            else {
                continue;
            };
            rows.entry(m).or_default();
            if matches!(it.s(link.edges.kind_of(first)), "inherit" | "decorate") {
                structural.entry(m).or_default().extend_from_slice(ids);
            }
        }
        for (m, mut ids) in structural {
            ids.sort_unstable();
            for id in ids
                .into_iter()
                .take_while(|&id| (id as usize) < link.edges.core_len())
            {
                edge(link, id, shapes.entry(m).or_default());
            }
        }
    }
    (finish(link, rows), finish(link, shapes))
}

fn extra(link: &Link) -> Key {
    let it = &link.core.it;
    let mut s = Stamp::default();
    let mut added: Vec<_> = link.symbols.added.iter().collect();
    added.sort_unstable_by_key(|(id, _)| it.s(**id));
    for (&id, fields) in added {
        (it.s(id), fields.len()).hash(&mut s);
        for &(k, v) in fields {
            (it.s(k), it.s(v)).hash(&mut s);
        }
    }
    for id in link.edges.core_len() as u32..link.edges.len() as u32 {
        if matches!(it.s(link.edges.kind_of(id)), "inherit" | "decorate") {
            it.s(link.module_of_edge(id)).hash(&mut s);
            edge(link, id, &mut s);
        }
    }
    let mut refined: Vec<_> = link
        .edges
        .refined
        .keys()
        .copied()
        .filter(|&id| matches!(it.s(link.edges.kind_of(id)), "inherit" | "decorate"))
        .collect();
    refined.sort_unstable();
    for id in refined {
        it.s(link.module_of_edge(id)).hash(&mut s);
        edge(link, id, &mut s);
    }
    let mut outside: Vec<_> = link.outside_bases.iter().collect();
    outside.sort_unstable();
    outside.hash(&mut s);
    s.key()
}

impl Journal {
    fn update(&mut self, tag: char, name: &str, old: Option<Key>, new: Option<Key>) -> bool {
        if old == new {
            return false;
        }
        self.changes.push((format!("{tag}{name}"), old, new));
        true
    }
    fn replace(&mut self, page: u32, tag: char, old: &Values, new: &Values) -> Result<(), String> {
        for (name, &value) in new {
            self.update(tag, name, old.get(name).copied(), Some(value));
        }
        for (name, &value) in old {
            if !new.contains_key(name) {
                self.update(tag, name, Some(value), None);
            }
        }
        if old != new || !self.valid {
            self.pages.push((page, pack(&Ordered(new))?));
        }
        Ok(())
    }
    fn patch_writers(&mut self, link: &Link, load: Load<'_>) -> Result<bool, String> {
        // Co-locate the two writer digests so changing an edge cannot
        // advance a module independently of its declarations.
        const WIDTH: u32 = 128;
        type Pair = (Values, Values);
        let encode = |pair: &Pair| pack(&(Ordered(&pair.0), Ordered(&pair.1)));
        let page = |name: &str| super::delta::pages::token(name) as u32 % WIDTH;
        let mut pages = FxHashMap::<u32, Pair>::default();
        let mut names: FxHashSet<&str> = self.dirty.iter().map(|&m| link.core.it.s(m)).collect();
        names.extend(self.listed.iter().map(String::as_str));
        if self.valid {
            for &name in &names {
                let id = page(name);
                if let std::collections::hash_map::Entry::Vacant(slot) = pages.entry(id) {
                    let Some(pair) = load(id).as_deref().and_then(unpack::<Pair>) else {
                        self.valid = false;
                        break;
                    };
                    slot.insert(pair);
                }
            }
        }
        self.writers = (
            !self.valid,
            if self.valid {
                self.dirty.len()
            } else {
                link.scopes.len()
            },
            pages.len(),
        );
        let (rows, shapes) = writers(
            link,
            self.valid.then_some(&self.dirty),
            &mut self.triple_inputs,
            &mut self.core_stamps,
        );
        if !self.valid {
            pages = (0..WIDTH).map(|i| (i, Pair::default())).collect();
            for (name, k) in rows {
                pages.get_mut(&page(&name)).unwrap().0.insert(name, k);
            }
            for (name, k) in shapes {
                pages.get_mut(&page(&name)).unwrap().1.insert(name, k);
            }
            for (id, pair) in pages {
                self.pages.push((id, encode(&pair)?));
            }
            return Ok(true);
        }
        let mut changed = FxHashSet::default();
        let mut structural = false;
        for name in names {
            let id = page(name);
            let (c, d) = pages.get_mut(&id).expect("pinned writer pair");
            for (tag, prior, next) in [('c', c, &rows), ('d', d, &shapes)] {
                let before = prior.get(name).copied();
                let after = next.get(name).copied();
                if before == after {
                    continue;
                }
                changed.insert(id);
                structural |= tag == 'd';
                self.changes.push((format!("{tag}{name}"), before, after));
                if let Some(key) = after {
                    prior.insert(name.to_owned(), key);
                } else {
                    prior.remove(name);
                }
            }
        }
        for id in changed {
            self.pages.push((id, encode(&pages[&id])?));
        }
        Ok(structural)
    }

    pub(super) fn refresh_labels(&self) -> bool {
        self.providers_changed || self.relist()
    }
    pub(super) fn relist(&self) -> bool {
        !self.listed.is_empty()
    }
    pub fn produce(
        &mut self,
        link: &Link,
        base: &Base,
        load: Load<'_>,
        threads: usize,
    ) -> Result<(), String> {
        let (tree, parent, paths, listed) = base;
        self.tree.clone_from(tree);
        self.parent.clone_from(parent);
        self.listed.clone_from(listed);
        let prior = load(256).as_deref().and_then(unpack::<(String, Key)>);
        let packed = load(200).as_deref().and_then(unpack::<Values>);
        self.valid = !parent.is_empty()
            && prior.as_ref().is_some_and(|(key, _)| key == parent)
            && packed.is_some();
        let paths: FxHashSet<_> = paths.iter().map(String::as_str).collect();
        for scope in &link.scopes {
            if paths.contains(&*link.core.facts.files[scope.file as usize].path) {
                self.dirty.insert(scope.module);
            }
        }
        // A deletion has no current scope. An old name may still be
        // present when a package becomes a module or another root wins.
        self.dirty
            .extend(listed.iter().filter_map(|m| link.core.it.get(m)));
        let changed = self.patch_writers(link, load)?;
        let next = packs(link, threads)?;
        let other = extra(link);
        self.replace(200, 'p', &packed.unwrap_or_default(), &next)?;
        for (key, _, _) in &self.changes {
            if let Some(m) = key.strip_prefix('p').and_then(|n| link.core.it.get(n)) {
                self.dirty.insert(m);
            }
        }
        self.pages.push((256, pack(&(tree, other))?));
        self.rebuilt = changed || prior.is_none_or(|(_, key)| key != other);
        Ok(())
    }

    pub(super) fn derive(
        &mut self,
        link: &Link,
        base: &Base,
        load: Load<'_>,
        kinds: &[super::plan::KindPlan],
    ) -> Result<(SymbolFacts, KindSets), String> {
        // Graph contributions and policy-specific labels advance independently.
        // A hit needs both predecessors to name the same link.
        self.valid &= load(256).as_deref() == Some(base.1.as_bytes());
        self.pages.push((256, base.0.as_bytes().to_vec()));
        if self.valid
            && !self.rebuilt
            && let Some(data) = load(3)
            && let Some(saved) = SymbolFacts::open(data)
        {
            return Ok(saved);
        }
        if !self.rebuilt {
            self.valid = false;
        }
        let facts = SymbolFacts::new(link);
        let sets = facts.kind_sets(link, kinds);
        self.rebuilt = true;
        self.pages.push((3, facts.encode(&sets)?));
        Ok((facts, sets))
    }
}

impl Rules {
    pub fn emit(&mut self, link: &Link, load: Load<'_>) -> Result<(), String> {
        let mut journal = std::mem::take(&mut self.journal);
        let met = Met::default();
        let cx = self.cx(link, &met)?;
        let read = |page| load(page).as_deref().and_then(unpack::<Values>);
        let labels = read(4);
        let offers = read(5);
        journal.valid &= labels.is_some()
            && offers.is_some()
            && (self.path_updates == 0 || journal.relist())
            && self.ordinals.is_empty();
        if journal.rebuilt || !journal.valid || load(6).is_none() {
            let symbols = super::delta::reverse::symbols(cx);
            let old = read(6);
            journal.valid &= old.is_some();
            journal.replace(6, 's', &old.unwrap_or_default(), &symbols)?;
        }
        // A new namespace can change ownership of a pack-added name
        // without changing any declaration. Keep that map independent.
        if journal.rebuilt || journal.relist() || !journal.valid || load(11).is_none() {
            let added = super::delta::reverse::added(cx);
            let old = read(11);
            journal.valid &= old.is_some();
            journal.replace(11, 's', &old.unwrap_or_default(), &added)?;
        }
        let mut labels = labels.unwrap_or_default();
        let all = journal.rebuilt || journal.refresh_labels() || !journal.valid;
        let mut next = Values::default();
        let candidates: Vec<_> = if all {
            self.modules
                .iter()
                .chain(&self.directory_ids)
                .copied()
                .collect()
        } else {
            journal
                .dirty
                .iter()
                .copied()
                .filter(|m| self.module_at.contains_key(m))
                .collect()
        };
        for m in candidates {
            let name = cx.text(m);
            let mut s = Stamp::default();
            let key = module_key(cx, m);
            journal.endpoints.insert(m, key);
            key.hash(&mut s);
            if let Some(h) = link.hand_outs.get(&m) {
                h.unread.hash(&mut s);
                for group in [
                    &h.kept,
                    &h.handed,
                    &h.unknown,
                    &h.unknown_values,
                    &h.listed_private,
                ] {
                    let mut names: Vec<_> = group.iter().map(|&id| cx.text(id)).collect();
                    names.sort_unstable();
                    names.hash(&mut s);
                }
            }
            next.insert(name.to_owned(), s.key());
        }
        if all {
            journal.replace(4, 'm', &labels, &next)?;
            labels = next;
        } else {
            let mut dirty = false;
            for (name, k) in next {
                dirty |= journal.update('m', &name, labels.insert(name.clone(), k), Some(k));
            }
            if dirty {
                journal.pages.push((4, pack(&Ordered(&labels))?));
            }
        }
        let current = self
            .offers
            .get()
            .map(|o| o.answers(cx, &labels))
            .unwrap_or_default();
        journal.replace(5, 'o', &offers.unwrap_or_default(), &current)?;
        self.journal = journal;
        Ok(())
    }
}

// A directory has no module slot. Store the names and rebind both kinds
// of owner against this link's strings.
#[derive(serde::Serialize, serde::Deserialize, Default)]
pub(super) struct Origins(
    #[serde(serialize_with = "ordered_map")] FxHashMap<String, Option<Vec<String>>>,
);
impl Origins {
    pub(super) fn lookup(
        &self,
        m: Sid,
        it: super::Strings<'_>,
        at: &FxHashMap<Sid, u32>,
    ) -> Option<super::Handed> {
        match self.0.get(it.s(m))? {
            None => Some(super::Handed::Unknown),
            Some(names) => Some(super::Handed::From(
                names
                    .iter()
                    .map(|name| {
                        let id = it.get(name)?;
                        Some((id, at.get(&id).copied()))
                    })
                    .collect::<Option<_>>()?,
            )),
        }
    }
}

impl Rules {
    pub(super) fn restore_columns(
        &mut self,
        link: &Link,
        load: Load<'_>,
        prior: Option<Origins>,
    ) -> Result<(), String> {
        if self.delta.is_none() {
            self.values = self.module_values(link, None)?;
            return Ok(());
        }
        let it = self.strings.with(&link.core.it);
        let mut origins = prior.unwrap_or_default();
        let mut changed = self.journal.origins_built;
        let mut update = |m: Sid| {
            let name = it.s(m);
            if let Some(item) = self.handed.get(&m) {
                let next = match item {
                    super::Handed::Unknown => None,
                    super::Handed::From(ids) => {
                        Some(ids.iter().map(|&(id, _)| it.s(id).to_owned()).collect())
                    }
                };
                if origins.0.get(name) != Some(&next) {
                    changed = true;
                    origins.0.insert(name.to_owned(), next);
                }
            } else if origins.0.remove(name).is_some() {
                changed = true;
            }
        };
        if self.journal.origins_built {
            for &m in self.handed.keys() {
                update(m);
            }
        } else {
            for &m in &self.journal.dirty {
                update(m);
            }
        }
        if changed {
            self.journal.pages.push((8, pack(&origins)?));
        }

        // Module domains see the path, supplied labels and this module's
        // hand-outs. The policy key binds provider columns. Replay contested
        // reads cold so that the conflict set is complete.
        let saved = (self.journal.valid && !self.journal.refresh_labels())
            .then(|| load(7))
            .flatten();
        let old = saved
            .as_deref()
            .and_then(unpack::<Columns>)
            .filter(|(layout, _)| *layout == self.layout)
            .map(|(_, cols)| cols);
        self.journal.columns_built = old.is_none();
        self.journal.valid &= old.is_some() || self.journal.refresh_labels();
        self.values = self.module_values(link, old)?;
        let dynamic = self
            .labels
            .fields
            .iter()
            .any(|f| f.domain.as_ref().is_some_and(|d| d.selector.is_some()));
        if self.journal.columns_built || dynamic {
            let data = if self.tainted.is_empty() && self.met_labelling.is_empty() {
                pack(&(&self.layout, &self.values))?
            } else {
                vec![0]
            };
            self.journal.pages.push((7, data));
        }
        Ok(())
    }
}
