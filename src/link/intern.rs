//! One string table for a link. Ids are dense u32s; id 0 is the empty string. The text of
//! every string sits in one buffer, so a string costs its bytes and two ids, not an allocation.

use rustc_hash::{FxHashMap, FxHasher};
use std::hash::{Hash, Hasher};
use std::sync::Arc;

pub type Sid = u32;
pub const EMPTY: Sid = 0;
/// The end of a chain of strings with one hash.
const NO_SID: Sid = Sid::MAX;

pub struct Interner {
    shared: Option<Arc<Shared>>,
    /// Every string's text, back to back, in id order.
    text: String,
    /// Where each string ends in `text`; it starts where the string before it ends.
    ends: Vec<u32>,
    /// The newest string with each text hash; `older` chains the others with the same hash.
    newest: FxHashMap<u64, Sid>,
    older: Vec<Sid>,
    joins: FxHashMap<(Sid, Sid), Sid>,
    segs: FxHashMap<Sid, Arc<[Sid]>>,
}

impl Default for Interner {
    fn default() -> Self {
        Self::new()
    }
}

pub fn hash_of(text: &str) -> u64 {
    let mut hasher = FxHasher::default();
    text.hash(&mut hasher);
    hasher.finish()
}

impl Interner {
    pub fn new() -> Self {
        let mut interner = Interner {
            shared: None,
            text: String::new(),
            ends: Vec::new(),
            newest: FxHashMap::default(),
            older: Vec::new(),
            joins: FxHashMap::default(),
            segs: FxHashMap::default(),
        };
        interner.intern("");
        interner
    }

    /// The id of `text` among the strings with hash `hash`.
    pub fn find(&self, hash: u64, text: &str) -> Option<Sid> {
        if let Some(shared) = &self.shared {
            return shared.lookup(hash, text, false);
        }
        let mut at = self.newest.get(&hash).copied().unwrap_or(NO_SID);
        while at != NO_SID {
            if self.s(at) == text {
                return Some(at);
            }
            at = self.older[at as usize];
        }
        None
    }

    pub fn intern(&mut self, text: &str) -> Sid {
        let hash = hash_of(text);
        if let Some(shared) = &self.shared {
            return shared.lookup(hash, text, true).expect("intern");
        }
        if let Some(id) = self.find(hash, text) {
            return id;
        }
        let id = self.ends.len() as Sid;
        self.text.push_str(text);
        self.ends.push(self.text.len() as u32);
        self.older
            .push(self.newest.insert(hash, id).unwrap_or(NO_SID));
        id
    }

    pub fn get(&self, text: &str) -> Option<Sid> {
        self.find(hash_of(text), text)
    }

    pub fn s(&self, id: Sid) -> &str {
        let at = id as usize;
        if let Some(shared) = &self.shared {
            if at < shared.base.len() {
                return shared.base.s(id);
            }
            return shared
                .slot(at - shared.base.len())
                .get()
                .expect("assigned id");
        }
        let start = if at == 0 {
            0
        } else {
            self.ends[at - 1] as usize
        };
        &self.text[start..self.ends[at] as usize]
    }

    /// Estimated heap bytes: the text, the ids, the hash chains and the join and split caches.
    pub fn heap(&self) -> usize {
        let table =
            |entries: usize, entry: usize| (entries * 8 / 7).next_power_of_two() * (entry + 1);
        let mut out = self.text.capacity() + 4 * (self.ends.capacity() + self.older.capacity());
        out += table(self.newest.capacity(), 12);
        out += table(self.joins.capacity(), 12);
        out += table(self.segs.capacity(), 20);
        out + self
            .segs
            .values()
            .map(|parts| 16 + 4 * parts.len())
            .sum::<usize>()
    }

    pub fn len(&self) -> usize {
        self.shared.as_ref().map_or_else(
            || self.ends.len(),
            |s| s.base.len() + s.index.lock().expect("string index").len(),
        )
    }

    pub fn is_empty(&self) -> bool {
        self.len() <= 1
    }

    /// `a + "." + b`, as Python's `".".join([a, b])`: an empty `a` still gets its dot.
    pub fn join(&mut self, a: Sid, b: Sid) -> Sid {
        if let Some(&joined) = self.joins.get(&(a, b)) {
            return joined;
        }
        let text = format!("{}.{}", self.s(a), self.s(b));
        let id = self.intern(&text);
        self.joins.insert((a, b), id);
        id
    }

    pub fn join_all(&mut self, base: Sid, rest: &[Sid]) -> Sid {
        let mut current = base;
        for &part in rest {
            current = self.join(current, part);
        }
        current
    }

    /// `".".join(parts)`; the empty string for no parts.
    pub fn from_segs(&mut self, parts: &[Sid]) -> Sid {
        match parts.split_first() {
            None => EMPTY,
            Some((&first, rest)) => self.join_all(first, rest),
        }
    }

    /// `text.split(".")`, interned. The empty string splits into one empty part, as in Python.
    pub fn segs(&mut self, id: Sid) -> Arc<[Sid]> {
        if let Some(found) = self.segs.get(&id) {
            return found.clone();
        }
        let text = self.s(id).to_string();
        let parts: Vec<Sid> = text.split('.').map(|part| self.intern(part)).collect();
        let shared: Arc<[Sid]> = parts.into();
        self.segs.insert(id, shared.clone());
        shared
    }

    /// The first dotted part.
    pub fn head(&mut self, id: Sid) -> Sid {
        self.segs(id)[0]
    }

    /// `text.rpartition(".")[0]`: everything before the last dot, or "" without a dot.
    pub fn parent(&mut self, id: Sid) -> Sid {
        let parts = self.segs(id);
        if parts.len() <= 1 {
            return EMPTY;
        }
        self.from_segs(&parts[..parts.len() - 1])
    }

    /// `text.rpartition(".")[2]`: the last dotted part.
    pub fn last(&mut self, id: Sid) -> Sid {
        let parts = self.segs(id);
        parts[parts.len() - 1]
    }
}

/// The producer and an on-demand decoder must agree on every Sid. Existing
/// borrowed strings stay valid while a lookup adds new ones. Only the small
/// suffix added during production needs shared storage.
type Chunk = std::sync::OnceLock<Box<[std::sync::OnceLock<Arc<str>>]>>;
pub(super) struct Shared {
    base: Interner,
    index: std::sync::Mutex<FxHashMap<Arc<str>, Sid>>,
    chunks: [Chunk; 32],
}

impl Shared {
    fn slot(&self, offset: usize) -> &std::sync::OnceLock<Arc<str>> {
        let n = offset + 64;
        let bit = n.ilog2();
        let size = 1usize << bit;
        &self.chunks[bit as usize - 6]
            .get_or_init(|| (0..size).map(|_| std::sync::OnceLock::new()).collect())[n - size]
    }

    fn lookup(&self, hash: u64, text: &str, insert: bool) -> Option<Sid> {
        if let Some(id) = self.base.find(hash, text) {
            return Some(id);
        }
        let mut ids = self.index.lock().expect("string index");
        if let Some(&id) = ids.get(text) {
            return Some(id);
        }
        if !insert {
            return None;
        }
        let offset = ids.len();
        let id = (self.base.len() + offset) as Sid;
        let value: Arc<str> = text.into();
        self.slot(offset).set(value.clone()).expect("fresh id");
        ids.insert(value, id);
        Some(id)
    }
}

impl Interner {
    pub(super) fn share(&mut self) -> std::sync::Weak<Shared> {
        let shared = Arc::new(Shared {
            base: std::mem::take(self),
            index: std::sync::Mutex::default(),
            chunks: std::array::from_fn(|_| std::sync::OnceLock::new()),
        });
        let handle = Arc::downgrade(&shared);
        self.shared = Some(shared);
        handle
    }

    pub(super) fn decoder(handle: &std::sync::Weak<Shared>) -> Self {
        Self {
            shared: Some(handle.upgrade().expect("active producer")),
            ..Self::new()
        }
    }

    pub(super) fn finish_shared(&mut self) {
        if let Some(shared) = self.shared.take() {
            let shared = Arc::try_unwrap(shared).ok().expect("no live decoder");
            let count = shared.index.lock().expect("string index").len();
            let mut base = shared.base;
            let mut left = count;
            for chunk in shared
                .chunks
                .into_iter()
                .filter_map(std::sync::OnceLock::into_inner)
            {
                for cell in chunk.into_vec().into_iter().take(left) {
                    base.intern(&cell.into_inner().expect("assigned id"));
                    left -= 1;
                }
            }
            *self = base;
        }
    }
}
