//! Candidate addresses cover rejected inputs as well as today's positives.
//! The record body lives once, either in the pack projection or behind
//! an offset into the writer's compressed candidate section.
use super::{
    FileWork, Reader, Writer,
    projection::{Postings, Projected, selected},
};
use crate::link::{
    Link,
    intern::Sid,
    produce::{EXPOSES, EdgeRow, KIND_NAMES, REFERENCE, range},
    resolve::Ent,
};
use rustc_hash::FxHashMap;
use std::sync::{
    Mutex, OnceLock,
    atomic::{AtomicUsize, Ordering},
};

pub type Fetch = Box<dyn Fn(&str) -> Result<Vec<u8>, String> + Send + Sync>;

// Exact pair of snapshot ids. On disk these are dictionary offsets
// in the writer, never process-local ids.
fn key(target: Ent) -> u64 {
    (u64::from(target.m) << 32) | u64::from(target.s)
}

#[derive(Default)]
pub(super) struct Directory {
    strings: Vec<Sid>,
    reference_keys: rustc_hash::FxHashSet<Sid>,
    digest: [u8; 32],
    records: Vec<Entry>,
    spans: Vec<(u8, u32)>,
}
struct Entry {
    kind: u8,
    at: u32,
    lookup: u64,
}

pub(super) fn write(w: &mut Writer<'_>, work: &FileWork) -> Vec<u8> {
    let mut payload = Writer::new(w.it, true);
    let callable = w.it.get("callable");
    let mut keys = rustc_hash::FxHashSet::default();
    for segment in &work.segments {
        for r in work.rows_of(segment).iter().filter(|r| !selected(r.kind)) {
            w.u8(r.kind);
            w.u32(payload.body.len() as u32);
            payload.row(work, r);
            match r.kind {
                REFERENCE => {
                    let (at, n) = r.attrs;
                    keys.extend(range(&work.attrs, (at, n)).iter().map(|&(k, _)| k));
                    w.u8(u8::from(r.target.is_some()));
                    if let Some(target) = r.target {
                        w.ent(target);
                    }
                }
                EXPOSES => {
                    let (i, n) = r.attrs;
                    let name = range(&work.attrs, (i, n))
                        .iter()
                        .find(|(k, _)| Some(*k) == callable)
                        .map_or(0, |&(_, v)| v);
                    w.sid(name);
                }
                _ => {}
            }
        }
    }
    w.sids(&keys);
    w.u32(payload.strings.len() as u32);
    for sid in payload.strings {
        w.sid(sid);
    }
    w.body.extend_from_slice(&digest(&payload.body));
    payload.body
}
fn digest(data: &[u8]) -> [u8; 32] {
    use sha2::{Digest, Sha256};
    Sha256::digest(data).into()
}
impl Directory {
    pub(super) fn read(r: &mut Reader<'_>, passes: &[(u8, u32)], n: usize) -> Result<Self, String> {
        let mut records = Vec::new();
        let count = passes
            .iter()
            .map(|p| p.1 as usize)
            .sum::<usize>()
            .checked_sub(n)
            .ok_or("short pass")?;
        let mut last = 0;
        for _ in 0..count {
            let kind = r.u8()?;
            let at = r.u32()?;
            if kind as usize >= KIND_NAMES.len()
                || selected(kind)
                || (!records.is_empty() && at <= last)
            {
                return Err("invalid candidate offset".into());
            }
            last = at;
            let lookup = if kind == EXPOSES {
                u64::from(r.sid()?)
            } else if kind == REFERENCE {
                match r.u8()? {
                    0 => u64::MAX,
                    1 => key(r.ent()?),
                    _ => return Err("invalid reference target".into()),
                }
            } else {
                0
            };
            records.push(Entry { kind, at, lookup });
        }
        let reference_keys = r.sids()?;
        let strings = (0..r.len()?)
            .map(|_| r.sid())
            .collect::<Result<Vec<_>, _>>()?;
        Ok(Self {
            strings,
            reference_keys,
            digest: r.bytes(32)?.try_into().expect("digest"),
            records,
            spans: passes.to_vec(),
        })
    }
}

struct Body {
    bytes: Vec<u8>,
    local: Mutex<Vec<Sid>>,
}
struct Value {
    row: EdgeRow,
    via: Vec<Ent>,
    attrs: Vec<(Sid, Sid)>,
}
struct Owner {
    path: String,
    file: u32,
    source: Projected,
    dirty: Option<Vec<u8>>,
    body: OnceLock<Body>,
    cache: OnceLock<Vec<OnceLock<Box<Value>>>>,
}

impl Owner {
    fn load(&self, table: &Table) -> Result<Body, String> {
        let bytes = match &self.dirty {
            Some(data) => data.clone(),
            None => (table.fetch)(&self.path)?,
        };
        if digest(&bytes) != self.source.directory.digest {
            return Err("candidate body mismatch".into());
        }
        let local = Mutex::new(self.source.directory.strings.clone());
        table.bytes.fetch_add(bytes.len(), Ordering::Relaxed);
        table.opens.fetch_add(1, Ordering::Relaxed);
        Ok(Body { bytes, local })
    }
    fn decode(&self, slot: &Slot, table: &Table) -> Result<Box<Value>, String> {
        let data = self.body.get_or_init(|| checked(self.load(table), table));
        let record = &self.source.directory.records[slot.local as usize];
        let mut local = data.local.lock().expect("candidate strings");
        let mut reader = Reader {
            body: &data.bytes,
            at: record.at as usize,
            local: std::mem::take(&mut *local),
        };
        let mut part = FileWork::default();
        let result = reader.row(&mut part);
        *local = reader.local;
        drop(local);
        let mut row = result?;
        if row.kind != slot.kind {
            return Err("wrong candidate kind".into());
        }
        row.file = self.file;
        row.owner = slot.owner;
        row.pass = slot.pass;
        table.reads.fetch_add(1, Ordering::Relaxed);
        Ok(Box::new(Value {
            row,
            via: part.via,
            attrs: part.attrs,
        }))
    }
    fn value(&self, slot: &Slot, table: &Table) -> &Value {
        let entries = self.cache.get_or_init(|| {
            (0..self.source.directory.records.len())
                .map(|_| OnceLock::new())
                .collect()
        });
        entries[slot.local as usize].get_or_init(|| checked(self.decode(slot, table), table))
    }
}

// Existing rule readers borrow a value. A damaged section cannot yield
// one, even temporarily. Unwind to the check boundary for cold repair.
// The table keeps the first failure, so the shell tells store damage
// from any other panic by asking the link (`Link::candidate_damage`).
fn checked<T>(value: Result<T, String>, table: &Table) -> T {
    value.unwrap_or_else(|e| {
        let message = table
            .damage
            .get_or_init(|| format!("candidate section unavailable: {e}"));
        std::panic::resume_unwind(Box::new(message.clone()))
    })
}

struct Slot {
    owner: u32,
    local: u32,
    pass: u8,
    kind: u8,
}
pub(crate) struct Table {
    owners: Vec<Owner>,
    slots: Vec<Slot>,
    fetch: Fetch,
    references: FxHashMap<u64, Vec<u32>>,
    reads: AtomicUsize,
    opens: AtomicUsize,
    bytes: AtomicUsize,
    count: usize,
    damage: OnceLock<String>,
}
impl Table {
    pub(crate) fn len(&self) -> usize {
        self.slots.len()
    }
    pub(crate) fn kind(&self, id: u32) -> u8 {
        self.slots[id as usize].kind
    }
    pub(crate) fn owner(&self, id: u32) -> u32 {
        self.slots[id as usize].owner
    }
    pub(crate) fn file(&self, id: u32) -> u32 {
        self.owners[self.owner(id) as usize].file
    }
    pub(crate) fn parts(&self, id: u32) -> (&EdgeRow, &[Ent], &[(Sid, Sid)]) {
        let s = &self.slots[id as usize];
        let owner = &self.owners[s.owner as usize];
        if selected(s.kind) {
            let w = &owner.source.work;
            let row = &w.rows[s.local as usize];
            (row, &w.via, &w.attrs)
        } else {
            let v = owner.value(s, self);
            (&v.row, &v.via, &v.attrs)
        }
    }
    pub(crate) fn callable(&self, id: u32) -> Option<Sid> {
        let s = self.slots.get(id as usize)?;
        if s.kind != EXPOSES {
            return None;
        }
        let name =
            self.owners[s.owner as usize].source.directory.records[s.local as usize].lookup as Sid;
        (name != 0).then_some(name)
    }
    /// A negative covers every reference in this writer. Positive keys
    /// still read the exact row for conflicts and duplicate suppression.
    pub(crate) fn may_have_attr(&self, id: u32, key: Sid) -> bool {
        self.kind(id) != REFERENCE
            || self.owners[self.owner(id) as usize]
                .source
                .directory
                .reference_keys
                .contains(&key)
    }

    pub(crate) fn matching(&self, t: Ent) -> impl Iterator<Item = u32> + '_ {
        let target = key(t);
        self.references
            .get(&target)
            .into_iter()
            .flatten()
            .copied()
            .filter(move |&id| {
                let slot = &self.slots[id as usize];
                self.owners[slot.owner as usize].source.directory.records[slot.local as usize]
                    .lookup
                    == target
            })
    }
}

impl Link {
    /// Why a stored candidate section could not be read, once a read failed. Rule readers meet
    /// the failure as a panic; this is the typed answer the shell repairs on.
    pub fn candidate_damage(&self) -> Option<String> {
        self.edges
            .candidates
            .as_ref()
            .and_then(|t| t.damage.get().cloned())
    }
    pub fn close_candidates(&mut self) {
        if let Some(t) = self.edges.candidates.as_mut() {
            t.fetch = Box::new(|_| Err("candidate reader closed".into()));
        }
    }
    pub fn candidate_counts(&self) -> (usize, usize, usize, usize) {
        self.edges
            .candidates
            .as_ref()
            .map_or_else(Default::default, |c| {
                (
                    c.count,
                    c.reads.load(Ordering::Relaxed),
                    c.opens.load(Ordering::Relaxed),
                    c.bytes.load(Ordering::Relaxed),
                )
            })
    }
    pub fn open_candidates(&mut self, fetch: Fetch) -> Result<(), String> {
        if self.projected.len() != self.scopes.len()
            || !self.edges.pack.is_empty()
            || self.pending_rows.len() != self.scopes.len()
        {
            return Err("missing writer directory".into());
        }
        let mut owners = Vec::new();
        let mut count = 0;
        for (i, (scope, mut source)) in self
            .scopes
            .iter()
            .zip(std::mem::take(&mut self.projected))
            .enumerate()
        {
            let path = self.core.facts.files[scope.file as usize].path.to_string();
            let dirty = if self.pending_rows[i] {
                None
            } else {
                Some(super::residual(
                    &self.core.it,
                    self.work[i].as_ref().ok_or("missing producer")?,
                ))
            };
            for row in &mut source.work.rows {
                row.owner = i as u32;
                row.file = scope.file;
            }
            count += source.directory.records.len();
            owners.push(Owner {
                file: scope.file,

                path,
                source,
                dirty,
                body: OnceLock::new(),
                cache: OnceLock::new(),
            });
        }
        let mut postings = Postings::default();
        let (slots, handles, references) = directory(&owners, count)?;
        for (o, ids) in owners.iter().zip(handles) {
            let p = &o.source;
            for &local in &p.targets {
                let r = &p.work.rows[local as usize];
                postings
                    .targets
                    .entry((
                        self.edges.kind_names[r.kind as usize],
                        r.target.ok_or("missing target")?,
                    ))
                    .or_default()
                    .push(ids[local as usize]);
            }
            for &local in &p.spellings {
                let r = &p.work.rows[local as usize];
                postings
                    .spelling
                    .entry((
                        self.edges.kind_names[r.kind as usize],
                        self.core.it.last(r.surface),
                    ))
                    .or_default()
                    .push(ids[local as usize]);
            }
        }
        self.edges.candidates = Some(Box::new(Table {
            owners,
            slots,
            fetch,
            references,
            count,
            reads: AtomicUsize::new(0),
            opens: AtomicUsize::new(0),
            bytes: AtomicUsize::new(0),
            damage: OnceLock::new(),
        }));
        self.pack_postings = Some(postings);
        self.index.forget();
        Ok(())
    }
    pub fn verify_traces(
        &mut self,
        traces: &std::collections::HashMap<String, Vec<u8>>,
    ) -> Result<(), String> {
        let checks = super::restore(&mut self.core.it, &self.core.facts, &self.scopes, traces)?;
        let table = self.edges.candidates.as_ref().ok_or("missing candidates")?;
        let mut restored: Vec<FileWork> = (0..checks.len()).map(|_| FileWork::default()).collect();
        for (id, s) in table.slots.iter().enumerate() {
            let i = s.owner as usize;
            if self.pending_rows[i] {
                let (row, via, attrs) = table.parts(id as u32);
                restored[i].take_rows(s.pass, std::slice::from_ref(row), via, attrs);
            }
        }
        for (i, (check, mut rows)) in checks.into_iter().zip(restored).enumerate() {
            if !self.pending_rows[i] {
                continue;
            }
            let mut work = check.ok_or("missing verification pass")?;
            for seg in &mut work.segments {
                seg.rows = rows.segment(seg.pass).map_or((0, 0), |s| s.rows);
            }
            work.rows = std::mem::take(&mut rows.rows);
            work.attrs = std::mem::take(&mut rows.attrs);
            work.via = std::mem::take(&mut rows.via);
            self.work[i] = Some(work);
        }
        Ok(())
    }
}

type Ordinals = (Vec<Slot>, Vec<Vec<u32>>, FxHashMap<u64, Vec<u32>>);
fn directory(owners: &[Owner], count: usize) -> Result<Ordinals, String> {
    let mut slots = Vec::with_capacity(
        count
            + owners
                .iter()
                .map(|o| o.source.work.rows.len())
                .sum::<usize>(),
    );

    let mut references = FxHashMap::<u64, Vec<u32>>::default();
    let mut handles: Vec<_> = owners
        .iter()
        .map(|o| vec![0u32; o.source.work.rows.len()])
        .collect();
    for pass in 0..super::PASSES.len() as u8 {
        for (i, o) in owners.iter().enumerate() {
            let p = &o.source;
            let Some(&(.., n)) = p.directory.spans.iter().find(|&&(k, _)| k == pass) else {
                continue;
            };
            let seg = p.work.segment(pass).ok_or("missing candidate pass")?;
            let mut j = seg.rows.0;
            let mut cursor = p
                .directory
                .spans
                .iter()
                .take_while(|&&(k, _)| k != pass)
                .map(|p| p.1 as usize)
                .sum::<usize>()
                - j as usize;
            for local in 0..n {
                let id = u32::try_from(slots.len()).map_err(|_| "candidate count overflow")?;
                let (kind, position) = if j < seg.rows.1 && p.places[j as usize] == local {
                    let row = &p.work.rows[j as usize];
                    handles[i][j as usize] = id;
                    j += 1;
                    (row.kind, j - 1)
                } else {
                    let at = cursor;
                    let r = p.directory.records.get(at).ok_or("missing candidate")?;
                    if r.kind == REFERENCE && r.lookup != u64::MAX {
                        references.entry(r.lookup).or_default().push(id);
                    }
                    cursor += 1;
                    (r.kind, at as u32)
                };
                slots.push(Slot {
                    owner: i as u32,
                    local: position,
                    pass,
                    kind,
                });
            }
        }
    }
    Ok((slots, handles, references))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::link::intern::Interner;
    use crate::link::{
        produce::{DECLARES, DECORATE},
        scope::Res,
    };
    fn mixed() -> (Interner, Table) {
        let mut it = Interner::new();
        let mut work = FileWork::default();
        for (i, kind) in [DECLARES, DECORATE, REFERENCE, REFERENCE]
            .into_iter()
            .enumerate()
        {
            let row = EdgeRow {
                kind,
                pass: 0,
                file: 0,
                owner: 0,
                line: i as u32 + 1,
                col: 0,
                scope: -1,
                res: Res::Resolved,
                ctx: 1,
                surface: 0,
                use_: 0,
                via: (0, 0),
                attrs: (0, 0),
                target: Some(Ent {
                    m: it.intern("module"),
                    s: it.intern(if i == 3 { "other" } else { "value" }),
                }),
            };
            work.take_rows(0, &[row], &[], &[]);
        }
        let mut w = Writer::new(&it, true);
        super::super::projection::write(&mut w, &work);
        let mut r = Reader {
            body: &w.body,
            at: 0,
            local: w.strings,
        };
        let source = Projected::read(&mut r, &[(0, 4)]).expect("round trip");

        let owners = vec![Owner {
            path: "a.py".into(),
            file: 0,
            source,
            dirty: Some(super::super::residual(&it, &work)),
            body: OnceLock::new(),
            cache: OnceLock::new(),
        }];
        let (slots, handles, references) = directory(&owners, 3).expect("complete directory");
        assert_eq!(handles, [vec![1]]);
        (
            it,
            Table {
                owners,
                slots,
                references,
                fetch: Box::new(|_| Err("unexpected read".into())),
                reads: AtomicUsize::new(0),
                opens: AtomicUsize::new(0),
                bytes: AtomicUsize::new(0),
                count: 3,
                damage: OnceLock::new(),
            },
        )
    }
    #[test]
    fn original_ordinals_and_wrong_kind() {
        let (_, mut t) = mixed();
        assert_eq!(t.parts(1).0.kind, DECORATE);
        assert_eq!(t.parts(0).0.kind, DECLARES);
        t.slots[2].kind = DECLARES;
        assert!(t.owners[0].decode(&t.slots[2], &t).is_err());
    }
    #[test]
    fn an_unreadable_section_is_recorded_as_damage() {
        let (_, mut t) = mixed();
        t.owners[0].dirty = None;
        let read = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            t.owners[0].decode(&t.slots[0], &t).is_ok()
        }));
        assert!(read.is_err());
        assert_eq!(
            t.damage.get().map(String::as_str),
            Some("candidate section unavailable: unexpected read")
        );
    }
    #[test]
    fn colliding_references_compare_both_names() {
        let (it, mut t) = mixed();
        let target = Ent {
            m: it.get("module").expect("present"),
            s: it.get("value").expect("present"),
        };
        t.references.get_mut(&key(target)).expect("present").push(3);
        assert_eq!(t.matching(target).collect::<Vec<_>>(), [2]);
        assert_eq!(t.opens.load(Ordering::Relaxed), 0);
    }
}
