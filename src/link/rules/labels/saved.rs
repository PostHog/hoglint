//! Path decisions are pure in (policy, module, path). Dynamic provider
//! data and domain reads are applied only after restoring those decisions.
use super::super::delta::pages::{ordered_map, ordered_set, pack, unpack};
use super::super::inputs::Stamp;
use super::{Cell, Export, Labels, NAMESPACE_PROBE, Namespace, namespace_paths};
use rustc_hash::{FxHashMap, FxHashSet};
use serde::{Deserialize, Serialize};
use std::hash::Hash;

#[derive(Serialize, Deserialize, Default)]
struct Saved {
    zones: Vec<String>,
    layout: [u8; 32],
    slots: Vec<usize>,
    // Decoded only for a different listing, to match the surviving paths.
    names: Vec<u8>,
    columns: Vec<Row>,
    #[serde(serialize_with = "ordered_map")]
    namespaces: FxHashMap<Box<str>, Namespace>,
    #[serde(serialize_with = "ordered_set")]
    clashes: FxHashSet<Box<str>>,
}
#[derive(Clone, Hash, PartialEq, Eq, Serialize, Deserialize)]
struct Row {
    values: Vec<Option<Cell>>,
    registry: Option<u16>,
    bits: u64,
    door: bool,
    conflicts: Vec<Option<usize>>,
}
impl Row {
    fn apply(&self, out: &mut Labels, i: u32) {
        for (c, v) in out.labels.iter_mut().zip(&self.values) {
            c.push(v.clone());
        }
        out.registry_of.push(self.registry);
        out.exports_of.push(self.bits);
        out.door_of.push(self.door);
        out.conflicts
            .extend(self.conflicts.iter().map(|&field| (i, field)));
    }
}

impl Labels {
    pub(super) fn restore_paths(
        &mut self,
        paths: &[&str],
        names: &[&str],
        exports: &[Export],
        previous: Option<&[u8]>,
    ) -> Result<(Vec<u8>, usize), String> {
        let old: Saved = previous.and_then(unpack).unwrap_or_default();
        for zone in &old.zones {
            self.zones.code(zone);
        }
        let mut stamp = Stamp::default();
        if previous.is_some() {
            (names, paths).hash(&mut stamp);
        }
        let layout = stamp.key();
        if layout == old.layout && old.slots.len() == names.len() {
            for (i, &slot) in old.slots.iter().enumerate() {
                old.columns[slot].apply(self, i as u32);
            }
            self.namespaces = old.namespaces;
            self.namespace_clashes = old.clashes;
            return Ok((Vec::new(), 0));
        }
        let prior: Vec<(String, String)> = unpack(&old.names).unwrap_or_default();
        self.paths_decoded = prior.len();
        let slots: FxHashMap<_, _> = prior
            .into_iter()
            .zip(old.slots)
            .map(|((m, p), id)| (m, (p, id)))
            .collect();
        let mut positions = Vec::new();
        let mut entries = Vec::new();
        let mut ids = FxHashMap::default();
        let mut updates = 0;
        for (i, (&name, &path)) in names.iter().zip(paths).enumerate() {
            let conflicts = self.conflicts.len();
            if let Some((_, id)) = slots.get(name).filter(|(p, _)| p == path) {
                old.columns[*id].apply(self, i as u32);
            } else {
                self.label_module(i as u32, path, name, exports);
                updates += 1;
            }
            if previous.is_some() {
                let row = Row {
                    values: self.labels.iter().map(|c| c[i].clone()).collect(),
                    registry: self.registry_of[i],
                    bits: self.exports_of[i],
                    door: self.door_of[i],
                    conflicts: self.conflicts[conflicts..].iter().map(|c| c.1).collect(),
                };
                let next = ids.len();
                let at = *ids.entry(row).or_insert(next);
                entries.push((name.to_owned(), path.to_owned()));
                positions.push(at);
            }
        }
        self.restore_namespaces(paths, names);
        if previous.is_none() {
            return Ok((Vec::new(), updates));
        }
        let mut columns: Vec<_> = ids.into_iter().collect();
        columns.sort_unstable_by_key(|e| e.1);
        let next = Saved {
            zones: self.zones.infos.iter().map(|z| z.name.clone()).collect(),
            layout,
            slots: positions,
            names: pack(&entries)?,
            columns: columns.into_iter().map(|(r, _)| r).collect(),
            namespaces: std::mem::take(&mut self.namespaces),
            clashes: std::mem::take(&mut self.namespace_clashes),
        };
        let bytes = pack(&next)?;
        self.namespaces = next.namespaces;
        self.namespace_clashes = next.clashes;
        Ok((bytes, updates))
    }

    fn restore_namespaces(&mut self, paths: &[&str], modules: &[&str]) {
        let (directories, clashes) = namespace_paths(paths, modules);
        self.namespace_clashes = clashes.into_iter().map(String::into_boxed_str).collect();
        let mut inside: FxHashMap<&str, Vec<u32>> = FxHashMap::default();
        for (_, directory) in &directories {
            inside.insert(directory.as_str(), Vec::new());
        }
        for (at, path) in paths.iter().enumerate() {
            let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
            if let Some(found) = inside.get_mut(parent) {
                found.push(at as u32);
            }
        }
        for (name, directory) in &directories {
            let path = format!("{directory}/{NAMESPACE_PROBE}");
            let found = &inside[directory.as_str()];
            let labels = self.label_namespace(&path, found);
            self.namespaces.insert(
                name.as_str().into(),
                Namespace {
                    directory: directory.clone(),
                    path,
                    inside: found.clone(),
                    labels,
                },
            );
        }
    }
}
