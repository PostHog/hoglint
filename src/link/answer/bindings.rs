//! An import's stable address lives in its path's view. The transient
//! witness number is needed only for presentation and pack refinements.
use super::views::Spans;
use super::{FileWork, PASSES, Reader, Writer, projection::Projected};
use crate::link::{
    intern::{Interner, Sid},
    produce::{IMPORT, KIND_NAMES, REBIND, range},
    resolve::Ent,
    scope::{Res, ctx},
};
use rustc_hash::FxHashMap;

#[derive(Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub(crate) struct Binding {
    pub kind: Sid,
    pub res: Res,
    pub context: u8,
    pub surface: Sid,
    pub names: Vec<Sid>,
    pub targets: Vec<Ent>,
    pub witness: u32,
    pub site: (u32, u32, u32),
    pub pack: Option<crate::link::address::WriterAddress>,
}

impl Binding {
    pub(crate) fn allows(&self, include: u8, exclude: u8) -> bool {
        (include == 0 || self.context & include != 0) && self.context & exclude == 0
    }
}
pub(crate) type Bindings = FxHashMap<(Sid, Sid), Vec<Binding>>;

pub(super) fn write(w: &mut Writer<'_>, work: &FileWork) -> Vec<u8> {
    w.u8(work.segments.len() as u8);
    for s in &work.segments {
        w.u8(s.pass);
        w.u32(s.rows.1 - s.rows.0);
    }
    super::projection::write(w, work)
}

#[derive(Default)]
pub(super) struct Directory {
    pub spans: Spans,
    pub projected: Vec<Projected>,
    totals: [u32; PASSES.len()],
    entries: Vec<(Sid, u8, Binding)>,
}
impl Directory {
    pub(super) fn read(
        &mut self,
        r: &mut Reader<'_>,
        it: &Interner,
        file: u32,
        module: Sid,
        handed: bool,
    ) -> Result<(), String> {
        let mut passes = Vec::new();
        let starts = self.totals;
        let mut seen = [false; PASSES.len()];
        for _ in 0..r.u8()? {
            let p = r.u8()? as usize;
            if p >= PASSES.len() || seen[p] {
                return Err("invalid writer pass".into());
            }
            seen[p] = true;
            let count = r.u32()?;
            passes.push((p as u8, count));
            self.totals[p] = starts[p].checked_add(count).ok_or("writer span overflow")?;
            if count != 0 {
                self.spans[p].push((file, count));
            }
        }
        let projection = Projected::read(r, &passes)?;
        if handed {
            let binds = it.get("binds");
            for (row, &local) in projection.work.rows.iter().zip(&projection.places) {
                if row.scope != -1 || !matches!(row.kind, IMPORT | REBIND) {
                    continue;
                }
                let kind = it
                    .get(KIND_NAMES[row.kind as usize])
                    .ok_or("missing import kind")?;
                let (at, n) = row.attrs;
                let names = range(&projection.work.attrs, (at, n))
                    .iter()
                    .filter_map(|&(k, v)| (Some(k) == binds).then_some(v))
                    .collect();
                self.entries.push((
                    module,
                    row.pass,
                    Binding {
                        kind,
                        res: row.res,
                        context: if row.ctx == 0 { ctx::PROD } else { row.ctx },
                        surface: row.surface,
                        names,
                        targets: row.target.into_iter().collect(),
                        witness: starts[row.pass as usize] + local,
                        site: (file, row.line, row.col),
                        pack: None,
                    },
                ));
            }
        }
        self.projected.push(projection);
        Ok(())
    }

    /// A writer whose view is not installed: no row, no binding, an empty projection, so the
    /// projections stay one per writer and every installed row keeps its order.
    pub(super) fn skip(&mut self) {
        self.projected.push(Projected::default());
    }

    pub(super) fn finish(self) -> Result<(Spans, Bindings), String> {
        let mut offsets = self.totals;
        let mut next = 0u32;
        for total in &mut offsets {
            let start = next;
            next = next
                .checked_add(*total)
                .ok_or("writer directory overflow")?;
            *total = start;
        }
        if next >= TAG {
            return Err("writer directory too large".into());
        }
        let mut by_kind = Bindings::default();
        for (m, p, mut binding) in self.entries {
            binding.witness += offsets[p as usize];
            by_kind.entry((m, binding.kind)).or_default().push(binding);
        }
        for bindings in by_kind.values_mut() {
            bindings.sort_unstable_by_key(|b| b.witness);
        }
        Ok((self.spans, by_kind))
    }
}

// A sparse link's current pack handles can overlap the virtual writer
// positions. These tokens may be used for witnesses only, never for a
// lookup in the emitted edge list.
pub(crate) const TAG: u32 = 1 << 31;
pub(crate) type SiteIndex = FxHashMap<u32, ((Sid, Sid), usize)>;

impl crate::link::Link {
    pub fn binding_site(&self, token: u32) -> Option<super::BindingSite<'_>> {
        if token & TAG == 0 {
            return None;
        }
        let by_kind = self.bindings.as_ref()?;
        let index = self.binding_sites.get_or_init(|| {
            let mut index = FxHashMap::default();
            for (&key, bindings) in by_kind {
                for (i, b) in bindings.iter().enumerate() {
                    index.insert(b.witness | TAG, (key, i));
                }
            }
            index
        });
        let (key, i) = index.get(&token)?;
        let b = by_kind.get(key)?.get(*i)?;
        let (file, line, col) = b.site;
        Some((b.kind, file, line, col, b.surface, &b.targets))
    }
}
