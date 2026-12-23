//! Source pages carry ordered results and their forward subscriptions.
//! Only a changed answer or a changed subscription opens a reverse page.
//! Slot addresses and input keys select stable buckets independently.
use super::{Cx, Part, reverse::Index};
use crate::link::intern::Sid;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet, FxHasher};
use serde::Serialize;
use serde::de::DeserializeOwned;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};

// Keep hash lookups while computing. Only the wire order must be independent
// of hash seeds, insertion order and the capacity of a restored table.
pub(in crate::link::rules) struct Ordered<'a, K, V, H>(
    pub(in crate::link::rules) &'a HashMap<K, V, H>,
);

impl<K: Ord + Serialize, V: Serialize, H> Serialize for Ordered<'_, K, V, H> {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        ordered_map(self.0, serializer)
    }
}

pub(in crate::link::rules) fn ordered_map<
    K: Ord + Serialize,
    V: Serialize,
    H,
    S: serde::Serializer,
>(
    map: &HashMap<K, V, H>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    let mut entries: Vec<_> = map.iter().collect();
    entries.sort_unstable_by_key(|&(key, _)| key);
    serializer.collect_map(entries)
}

pub(in crate::link::rules) fn ordered_set<K: Ord + Serialize, H, S: serde::Serializer>(
    set: &HashSet<K, H>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    let mut entries: Vec<_> = set.iter().collect();
    entries.sort_unstable();
    serializer.collect_seq(entries)
}

const WIDTH: u32 = 128;
pub(super) type Read<'a> = &'a dyn Fn(u32) -> Option<Vec<u8>>;
type Names = FxHashMap<String, Part>;
type Bucket = Vec<(String, Part)>;

pub(in crate::link::rules) fn token(name: &str) -> u64 {
    let mut h = FxHasher::default();
    name.hash(&mut h);
    h.finish()
}
fn page(key: u64) -> u32 {
    key as u32 % WIDTH
}

pub(in crate::link::rules) fn pack<T: Serialize>(v: &T) -> Result<Vec<u8>, String> {
    let data =
        bincode::serde::encode_to_vec(v, bincode::config::standard()).map_err(|e| e.to_string())?;
    Ok(lz4_flex::compress_prepend_size(&data))
}
pub(in crate::link::rules) fn unpack<T: DeserializeOwned>(data: &[u8]) -> Option<T> {
    let raw = lz4_flex::decompress_size_prepended(data).ok()?;
    let (value, n) = bincode::serde::decode_from_slice(
        &raw,
        bincode::config::standard().with_limit::<536_870_912>(),
    )
    .ok()?;
    (n == raw.len()).then_some(value)
}

#[derive(Default)]
pub(super) struct Pages {
    cold: bool,
    fetched: FxHashSet<u32>,
    dirty: FxHashSet<u32>,
    opened: FxHashMap<u32, FxHashMap<u64, Vec<u32>>>,
    changed: FxHashSet<u32>,
}
impl Pages {
    pub(super) fn reset(&mut self) {
        self.cold = true;
        self.dirty.extend(0..WIDTH);
        self.changed.extend(0..WIDTH);
    }
    pub(super) fn mark(&mut self, name: &str) {
        self.dirty.insert(page(token(name)));
    }
    pub(super) fn open(&mut self, data: &[u8]) -> Option<(Names, Index)> {
        if data.is_empty() {
            self.reset();
            return Some((Names::default(), Index::default()));
        }
        Some((Names::default(), unpack(data)?))
    }

    pub(super) fn fetch(
        &mut self,
        cx: Cx<'_>,
        parts: &mut Names,
        read: Read<'_>,
        wanted: Option<&FxHashSet<Sid>>,
    ) -> Option<()> {
        if self.cold {
            return Some(());
        }
        let mut needed: Vec<_> = if let Some(ids) = wanted {
            ids.iter().map(|&m| page(token(cx.text(m)))).collect()
        } else {
            (0..WIDTH).collect()
        };
        needed.retain(|i| self.fetched.insert(*i));
        let raw: Vec<_> = needed.into_iter().map(read).collect::<Option<_>>()?;
        let batches: Vec<Bucket> = cx
            .rules
            .pool
            .install(|| raw.par_iter().map(|b| unpack(b)).collect::<Option<_>>())?;
        for sources in batches {
            parts.extend(sources);
        }
        Some(())
    }
    fn postings(&mut self, key: u64, read: Read<'_>) -> Option<&mut FxHashMap<u64, Vec<u32>>> {
        let at = page(key);
        if let std::collections::hash_map::Entry::Vacant(e) = self.opened.entry(at) {
            let rows = if self.cold {
                FxHashMap::default()
            } else {
                unpack(&read(WIDTH + at)?)?
            };
            e.insert(rows);
        }
        self.opened.get_mut(&at)
    }
    pub(super) fn readers(
        &mut self,
        key: &str,
        read: Read<'_>,
        slots: &mut FxHashSet<u32>,
    ) -> Option<()> {
        if !self.cold {
            let k = token(key);
            if let Some(list) = self.postings(k, read)?.get(&k) {
                slots.extend(list);
            }
        }
        Some(())
    }
    pub(super) fn patch(
        &mut self,
        slot: u32,
        old: &[u64],
        new: &[u64],
        read: Read<'_>,
    ) -> Option<()> {
        for &k in old {
            if new.binary_search(&k).is_err() {
                self.changed.insert(page(k));
                let rows = self.postings(k, read)?;
                let list = rows.get_mut(&k)?;
                list.retain(|n| *n != slot);
                if list.is_empty() {
                    rows.remove(&k);
                }
            }
        }
        for &k in new {
            if old.binary_search(&k).is_err() {
                self.changed.insert(page(k));
                self.postings(k, read)?.entry(k).or_default().push(slot);
            }
        }
        Some(())
    }
    pub(super) fn write(
        &mut self,
        cx: Cx<'_>,
        parts: &FxHashMap<Sid, Part>,
        index: &Index,
        out: &mut Vec<(u32, Vec<u8>)>,
    ) -> Result<(), String> {
        let mut batches: Vec<_> = (0..WIDTH).map(|_| Vec::new()).collect();
        for (&m, part) in parts {
            let name = cx.text(m);
            let at = page(token(name));
            if self.dirty.contains(&at) {
                batches[at as usize].push((name, part));
            }
        }
        let chunks: Result<Vec<_>, String> = cx.rules.pool.install(|| {
            batches
                .into_par_iter()
                .enumerate()
                .filter(|(i, _)| self.dirty.contains(&(*i as u32)))
                .map(|(i, mut b)| {
                    b.sort_unstable_by_key(|r| r.0);
                    Ok((i as u32, pack(&b)?))
                })
                .collect()
        });
        out.extend(chunks?);
        for &i in &self.changed {
            let rows = self.opened.entry(i).or_default();
            for slots in rows.values_mut() {
                slots.sort_unstable();
            }
            out.push((WIDTH + i, pack(&Ordered(rows))?));
        }
        out.push((WIDTH * 2, pack(index)?));
        Ok(())
    }
}
