//! Ordered pack answers belong to a writer, not a numeric snapshot id.
//! A writer page is checked by path and digest. Within it a short posting
//! names a projected row; that row owns the canonical key and site.
use super::{FileWork, Reader, Segment, Writer};
use crate::link::produce::{DECORATE, DOTTED, IMPORT, REBIND};

pub(super) fn selected(kind: u8) -> bool {
    matches!(kind, IMPORT | REBIND | DOTTED | DECORATE)
}

#[derive(Default)]
pub(crate) struct Projected {
    pub(super) directory: super::candidates::Directory,
    pub work: FileWork,
    pub places: Vec<u32>,
    pub targets: Vec<u32>,
    pub spellings: Vec<u32>,
}

fn positions(w: &mut Writer<'_>, entries: &[u32]) {
    w.u32(entries.len() as u32);
    for &at in entries {
        let small = u16::try_from(at).unwrap_or(u16::MAX);
        w.body.extend_from_slice(&small.to_le_bytes());
        if small == u16::MAX {
            w.u32(at);
        }
    }
}

pub(super) fn write(w: &mut Writer<'_>, work: &FileWork) -> Vec<u8> {
    let mut keys = Vec::new();
    for segment in &work.segments {
        let rows = work.rows_of(segment);
        w.u32(rows.iter().filter(|r| selected(r.kind)).count() as u32);
        for (i, row) in rows.iter().enumerate() {
            if selected(row.kind) {
                w.u32(i as u32);
                w.row(work, row);
                keys.push(row);
            }
        }
    }
    let mut targets = Vec::new();
    let mut spellings = Vec::new();
    for (i, r) in keys.iter().enumerate() {
        if r.target.is_some() {
            targets.push(i as u32);
        }
        if r.surface != 0 {
            spellings.push(i as u32);
        }
    }
    // Sort on text so a cold and a patched writer encode identically.
    targets.sort_by_key(|&i| {
        let row = keys[i as usize];
        let t = row.target.expect("filtered target");
        (row.kind, w.it.s(t.m), w.it.s(t.s))
    });
    spellings.sort_by_key(|&i| {
        let row = keys[i as usize];
        (row.kind, w.it.s(row.surface).rsplit('.').next())
    });
    positions(w, &targets);
    positions(w, &spellings);
    super::candidates::write(w, work)
}

fn posting(r: &mut Reader<'_>, work: &FileWork, target: bool) -> Result<Vec<u32>, String> {
    let eligible = |row: &crate::link::produce::EdgeRow| {
        if target {
            row.target.is_some()
        } else {
            row.surface != 0
        }
    };
    let n = r.len()?;
    if n != work.rows.iter().filter(|x| eligible(x)).count() {
        return Err("missing projected reference".into());
    }
    let mut seen = vec![false; work.rows.len()];
    let mut out = Vec::with_capacity(n);
    for _ in 0..n {
        let small = u16::from_le_bytes(r.bytes(2)?.try_into().expect("two bytes"));
        let i = if small == u16::MAX {
            r.u32()?
        } else {
            u32::from(small)
        };
        if !eligible(
            work.rows
                .get(i as usize)
                .ok_or("invalid projected reference")?,
        ) || std::mem::replace(&mut seen[i as usize], true)
        {
            return Err("wrong projected reference".into());
        }
        out.push(i);
    }
    Ok(out)
}

impl Projected {
    pub(super) fn read(r: &mut Reader<'_>, passes: &[(u8, u32)]) -> Result<Self, String> {
        let mut work = FileWork::default();
        let mut places = Vec::new();
        for &(pass, n) in passes {
            let start = places.len() as u32;
            let mut last = None;
            for _ in 0..r.len()? {
                let local = r.u32()?;
                if local >= n || last.is_some_and(|i| local <= i) {
                    return Err("bad projected ordinal".into());
                }
                last = Some(local);
                let mut row = r.row(&mut work)?;
                if !selected(row.kind) {
                    return Err("wrong projected kind".into());
                }
                row.pass = pass;
                work.rows.push(row);
                places.push(local);
            }
            work.segments.push(Segment {
                pass,
                ops: Vec::new(),
                rows: (start, places.len() as u32),
            });
        }
        let targets = posting(r, &work, true)?;
        let spellings = posting(r, &work, false)?;
        let directory = super::candidates::Directory::read(r, passes, work.rows.len())?;
        if r.at != r.body.len() {
            return Err("extra projection data".into());
        }
        Ok(Self {
            directory,
            work,
            places,
            targets,
            spellings,
        })
    }
}
use crate::link::{intern::Sid, resolve::Ent};
use rustc_hash::FxHashMap;

#[derive(Default)]
pub(crate) struct Postings {
    pub targets: FxHashMap<(Sid, Ent), Vec<u32>>,
    pub spelling: FxHashMap<(Sid, Sid), Vec<u32>>,
}
