//! Reverse subscriptions to the frozen graph. Keep empty keys: a new
//! binding or a newly offered name can change a previously clean source.
use super::{Cx, Inputs, Key, Part, Stamp};
use crate::link::intern::Sid;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::{Deserialize, Serialize};
use std::hash::Hash;

use super::pages::{Pages, Read};

#[derive(Default, Serialize, Deserialize)]
pub(super) struct Index {
    tree: String,
    ranks: Key,
    layout: String,
    slots: Vec<u32>,
    extra: Vec<(String, u32)>,
}
pub(in crate::link::rules) fn added(cx: Cx<'_>) -> FxHashMap<String, Key> {
    let mut symbols = FxHashMap::<Sid, Stamp>::default();
    let mut added: Vec<_> = cx.link.symbols.added.iter().collect();
    added.sort_unstable_by_key(|(name, _)| cx.text(**name));
    for (name, fields) in added {
        let text = cx.text(*name);
        let m = cx.module_of_symbol(text).map_or(*name, |p| p.0);
        let s = symbols.entry(m).or_default();
        (
            text,
            cx.rules.kind_sets.get(text),
            cx.rules.kind_sets.uncertain(text),
        )
            .hash(s);
        for export in &cx.rules.exports {
            if !export.subclass_of.is_empty() {
                (cx.rules.export_member(cx.link, export, Some(text)) as u8).hash(s);
            }
        }
        for &(k, v) in fields {
            (cx.text(k), cx.text(v)).hash(s);
        }
    }
    symbols
        .into_iter()
        .map(|(m, s)| (cx.text(m).to_owned(), s.key()))
        .collect()
}

pub(in crate::link::rules) fn symbols(cx: Cx<'_>) -> FxHashMap<String, Key> {
    let mut symbols = FxHashMap::<Sid, Stamp>::default();
    for &(id, kind, file) in &cx.link.symbols.order {
        let name = cx.text(id);
        let Some(&scope) = cx.link.scope_of_file.get(&file) else {
            continue;
        };
        let m = cx.link.scopes[scope as usize].module;
        let s = symbols.entry(m).or_default();
        (
            name,
            kind,
            cx.rules.kind_sets.get(name),
            cx.rules.kind_sets.uncertain(name),
        )
            .hash(s);
        if kind == 2 {
            for e in &cx.rules.exports {
                if !e.subclass_of.is_empty() {
                    (cx.rules.export_member(cx.link, e, Some(name)) as u8).hash(s);
                }
            }
        }
    }
    symbols
        .into_iter()
        .map(|(m, s)| (cx.text(m).to_owned(), s.key()))
        .collect()
}

impl Index {
    pub(super) fn accepts(&self, cx: Cx<'_>, ranks: Key) -> bool {
        cx.rules
            .delta
            .as_ref()
            .is_some_and(|(_, parent, _, _)| !parent.is_empty() && parent == &self.tree)
            && self.ranks == ranks
            && cx.rules.journal.valid
            && cx.rules.emitted.get().is_some()
    }
    pub(super) fn pinned(&self, cx: Cx<'_>, ranks: Key) -> Option<FxHashMap<Sid, u32>> {
        if !self.accepts(cx, ranks)
            || cx.rules.journal.relist()
            || self.layout != cx.rules.layout
            || self.slots.len() != cx.rules.modules.len()
        {
            return None;
        }
        let mut slots: FxHashMap<_, _> = cx
            .rules
            .modules
            .iter()
            .copied()
            .zip(self.slots.iter().copied())
            .collect();
        for (name, slot) in &self.extra {
            slots.insert(cx.it().get(name)?, *slot);
        }
        Some(slots)
    }

    pub(super) fn select(
        mut self,
        input: &Inputs<'_>,
        old: &FxHashMap<String, Part>,
        pages: &mut Pages,
        read: Read<'_>,
        rebind: bool,
    ) -> Option<(Self, FxHashSet<Sid>, bool)> {
        let cx = input.cx;
        let full = !self.accepts(cx, input.ranks);
        let mut changed = FxHashSet::default();
        let mut slots = FxHashSet::default();
        let tree = cx
            .rules
            .delta
            .as_ref()
            .map(|d| d.0.clone())
            .unwrap_or_default();
        if full {
            changed.extend(input.slots.keys().copied());
        } else {
            let keys = cx.rules.emitted.get()?;
            for key in keys {
                let name = &key[1..];
                match key.as_bytes()[0] {
                    b'p' | b'c' => {
                        if let Some(m) = cx.it().get(name).filter(|m| input.slots.contains_key(m)) {
                            changed.insert(m);
                        } else if !rebind {
                            return None;
                        }
                    }
                    b's' | b'd' => pages.readers(&format!("m{name}"), read, &mut slots)?,
                    _ => pages.readers(key, read, &mut slots)?,
                }
            }
        }
        for (&m, &slot) in input.slots {
            if slots.contains(&slot) || (rebind && !old.contains_key(cx.text(m))) {
                changed.insert(m);
            }
        }
        for (name, part) in old {
            if cx
                .it()
                .get(name)
                .is_none_or(|m| !input.slots.contains_key(&m))
            {
                pages.mark(name);
                pages.patch(part.stored.slot, &part.reads, &[], read)?;
            }
        }

        if rebind {
            self.layout.clone_from(&cx.rules.layout);
            self.slots = cx.rules.modules.iter().map(|m| input.slots[m]).collect();
            self.extra = input
                .slots
                .iter()
                .filter(|(m, _)| !cx.rules.module_at.contains_key(*m))
                .map(|(&m, &slot)| (cx.text(m).to_owned(), slot))
                .collect();
            self.extra.sort_unstable();
        }
        self.tree = tree;
        self.ranks = input.ranks;
        Some((self, changed, full))
    }
}
