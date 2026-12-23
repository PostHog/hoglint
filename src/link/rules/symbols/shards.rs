//! Derived answers in independently compressed name ranges. Keep their
//! encoded backing in the pinned shell image so Rayon workers need no
//! Python callback or filesystem access. Only a positive name lookup
//! inflates a range. A hash collision still has to match the exact name.
use super::super::delta::pages::{pack, token, unpack};
use super::{KindSets, SymbolFacts};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};

const WIDTH: usize = 16;

#[derive(Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub(super) struct Row {
    pub(super) bases: Vec<String>,
    pub(super) decorators: Vec<String>,
    pub(super) frozen: Vec<String>,
    pub(super) kinds: Vec<usize>,
    pub(super) unknown: bool,
}
type Block = Vec<(String, Row)>;

#[derive(Default, Serialize, Deserialize)]
struct Directory {
    // Entries sorted by token, separately from the owner-ordered payload.
    index: Vec<(u64, u32)>,
    ends: Vec<usize>,
    conflicts: Vec<String>,
    // Independent reverse lists for inventory queries. None denotes unknown.
    members: BTreeMap<Option<usize>, Vec<u8>>,
}

pub(super) struct Shards {
    directory: Directory,
    backing: Vec<u8>,
    blocks: Vec<OnceLock<Block>>,
    opened: AtomicUsize,
}

/// A page of `rows`, sorted by name: blocks of `WIDTH` rows, then the directory.
pub(super) fn encode_rows(rows: &[(String, Row)]) -> Result<Vec<u8>, String> {
    let mut data = Vec::new();
    let mut directory = Directory::default();
    let mut members = BTreeMap::<Option<usize>, Vec<&str>>::new();
    for (slot, block) in rows.chunks(WIDTH).enumerate() {
        for (name, row) in block {
            directory.index.push((token(name), slot as u32));
            if row.kinds.len() > 1 {
                directory.conflicts.push(name.clone());
            }
            for &kind in &row.kinds {
                members.entry(Some(kind)).or_default().push(name);
            }
            if row.unknown {
                members.entry(None).or_default().push(name);
            }
        }
        data.extend(pack(&block)?);
        directory.ends.push(data.len());
    }
    for (kind, names) in members {
        directory.members.insert(kind, pack(&names)?);
    }
    directory.index.sort_unstable();
    let footer = pack(&directory)?;
    data.extend_from_slice(&footer);
    data.extend_from_slice(&(footer.len() as u64).to_le_bytes());
    Ok(data)
}

impl SymbolFacts {
    pub(in crate::link::rules) fn encode(&self, kinds: &KindSets) -> Result<Vec<u8>, String> {
        let mut rows = BTreeMap::<&str, Row>::new();
        for (name, v) in &self.bases {
            rows.entry(name).or_default().bases.clone_from(v);
        }
        for (name, v) in &self.decorators {
            rows.entry(name).or_default().decorators.clone_from(v);
        }
        for (name, v) in &self.frozen_by {
            rows.entry(name).or_default().frozen.clone_from(v);
        }
        for (name, v) in &kinds.kinds_of {
            rows.entry(name).or_default().kinds.clone_from(v);
        }
        for name in &kinds.unknown {
            rows.entry(name).or_default().unknown = true;
        }
        let rows: Vec<(String, Row)> = rows
            .into_iter()
            .map(|(name, row)| (name.to_owned(), row))
            .collect();
        encode_rows(&rows)
    }

    pub(in crate::link::rules) fn open(mut data: Vec<u8>) -> Option<(Self, KindSets)> {
        let (raw, size) = data.split_at_checked(data.len().checked_sub(8)?)?;
        let start = raw
            .len()
            .checked_sub(u64::from_le_bytes(size.try_into().ok()?) as usize)?;
        let directory: Directory = unpack(&raw[start..])?;
        if directory.ends.last().copied().unwrap_or_default() != start {
            return None;
        }
        data.truncate(start);
        let shared = Arc::new(Shards {
            blocks: (0..directory.ends.len()).map(|_| OnceLock::new()).collect(),
            directory,
            backing: data,
            opened: AtomicUsize::new(0),
        });
        Some((
            Self {
                saved: Some(shared.clone()),
                ..Self::default()
            },
            KindSets {
                saved: Some(shared),
                ..KindSets::default()
            },
        ))
    }

    /// The opened page itself, for a focused check that patches it (`page.rs`).
    pub(super) fn shards(&self) -> Option<Arc<Shards>> {
        self.saved.clone()
    }
    pub(in crate::link::rules) fn counts(&self) -> (usize, usize) {
        self.saved.as_ref().map_or((0, 0), |s| {
            (s.blocks.len(), s.opened.load(Ordering::Relaxed))
        })
    }
}

impl Shards {
    /// Every row of the page, in name order, each block read once more.
    pub(super) fn all_rows(&self) -> Vec<(String, Row)> {
        let mut out = Vec::new();
        for i in 0..self.directory.ends.len() {
            let start = if i == 0 {
                0
            } else {
                self.directory.ends[i - 1]
            };
            let block: Block =
                unpack(&self.backing[start..self.directory.ends[i]]).expect("checked symbol block");
            out.extend(block);
        }
        out
    }

    /// The names of each kind (None: of unknown kind), in name order.
    fn member_list(&self, kind: Option<usize>) -> Vec<String> {
        self.directory
            .members
            .get(&kind)
            .map(|data| unpack(data).expect("checked member list"))
            .unwrap_or_default()
    }

    pub(super) fn get(&self, name: &str) -> Option<&Row> {
        let hash = token(name);
        let index = &self.directory.index;
        let first = index.partition_point(|entry| entry.0 < hash);
        for &(key, id) in &index[first..] {
            if key != hash {
                break;
            }
            let i = id as usize;
            let block = self.blocks[i].get_or_init(|| {
                self.opened.fetch_add(1, Ordering::Relaxed);
                let start = if i == 0 {
                    0
                } else {
                    self.directory.ends[i - 1]
                };
                // The manifest verifies the entire encoded image before it reaches us.
                unpack(&self.backing[start..self.directory.ends[i]]).expect("checked symbol block")
            });
            if let Ok(at) = block.binary_search_by(|row| row.0.as_str().cmp(name)) {
                return Some(&block[at].1);
            }
        }
        None
    }
}

impl KindSets {
    /// The saved row of `name`: the overlay's when it has one, else the page's.
    fn stored<'s>(&'s self, saved: &'s Shards, name: &str) -> Option<&'s Row> {
        if let Some(row) = self.overlay.as_ref().and_then(|rows| rows.get(name)) {
            return Some(row);
        }
        saved.get(name)
    }
    pub(in crate::link::rules) fn get(&self, name: &str) -> Option<&Vec<usize>> {
        if let Some(saved) = &self.saved {
            let kinds = &self.stored(saved, name)?.kinds;
            return (!kinds.is_empty()).then_some(kinds);
        }
        self.kinds_of.get(name)
    }
    pub(in crate::link::rules) fn uncertain(&self, name: &str) -> bool {
        if let Some(saved) = &self.saved {
            return self.stored(saved, name).is_some_and(|r| r.unknown);
        }
        self.unknown.contains(name)
    }
    /// The page's names whose row the overlay replaces left out, the overlay's rows that `keep`
    /// added, in name order, as a page made from the merged rows lists them.
    fn merged(&self, mut saved: Vec<String>, keep: impl Fn(&Row) -> bool) -> Vec<String> {
        let Some(rows) = &self.overlay else {
            return saved;
        };
        saved.retain(|name| !rows.contains_key(name));
        saved.extend(
            rows.iter()
                .filter(|(_, row)| keep(row))
                .map(|(name, _)| name.clone()),
        );
        saved.sort_unstable();
        saved
    }
    pub(in crate::link::rules) fn conflicts(&self) -> Vec<String> {
        if let Some(saved) = &self.saved {
            return self.merged(saved.directory.conflicts.clone(), |row| row.kinds.len() > 1);
        }
        self.kinds_of
            .iter()
            .filter(|(_, v)| v.len() > 1)
            .map(|(name, _)| name.clone())
            .collect()
    }
    pub(in crate::link::rules) fn members(&self, kind: Option<usize>) -> Vec<String> {
        if let Some(saved) = &self.saved {
            return self.merged(saved.member_list(kind), |row| match kind {
                Some(kind) => row.kinds.contains(&kind),
                None => row.unknown,
            });
        }
        if let Some(i) = kind {
            self.kinds_of
                .iter()
                .filter(|(_, v)| v.contains(&i))
                .map(|(name, _)| name.clone())
                .collect()
        } else {
            self.unknown.iter().cloned().collect()
        }
    }
}
