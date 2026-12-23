//! Materialized consumer columns. Each file owns its rows, including
//! shadowed definitions. The current inventory supplies the merge order.
//! No interner id or absolute edge number is stored.
use super::{FileWork, PASSES, Reader, UNREAD_CAUSES, Write, Writer, parse};
use crate::link::{
    Link,
    intern::{Interner, Sid},
    produce::{KIND_NAMES, Symbols},
};
use rayon::prelude::*;
use rustc_hash::FxHashMap;
use std::collections::BTreeMap;

fn encode_scope(w: &mut Writer<'_>, scope: &crate::link::scope::Scope) {
    w.u32(scope.qualnames.len() as u32);
    for (&name, &inside) in scope.qualnames.iter().zip(&scope.in_function) {
        w.sid(name);
        w.u8(u8::from(inside));
    }
}

pub fn encode(it: &Interner, work: &FileWork, scope: &crate::link::scope::Scope) -> Vec<u8> {
    encode_pair(it, work, scope).0
}

/// The directory already writes every residual row to authenticate
/// its offset. Give publication those bytes instead of encoding twice.
pub fn encode_pair(
    it: &Interner,
    work: &FileWork,
    scope: &crate::link::scope::Scope,
) -> (Vec<u8>, Vec<u8>) {
    let mut w = Writer::new(it, true);
    encode_scope(&mut w, scope);
    // Symbol order determines the first slot and the last defining file.
    let mut columns: [Vec<&Write>; 12] = Default::default();
    for segment in &work.segments {
        for op in &segment.ops {
            let at = match op {
                Write::Symbol(..) => 0,
                Write::HandOut(..) => 1,
                Write::Defined(..) => 2,
                Write::Bound(..) => 3,
                Write::Rebound(..) => 4,
                Write::ComputedRead(..) => 5,
                Write::Sequence(..) => 6,
                Write::Declared(..) => 7,
                Write::Attribute(..) => 8,
                Write::UnreadCause(..) => 9,
                Write::ComputedLoad(..) => 10,
                Write::RegistryCall(..) => 11,
                _ => continue,
            };
            columns[at].push(op);
        }
    }
    for column in columns {
        w.u32(column.len() as u32);
        for op in column {
            match op {
                Write::Symbol(n, k) => {
                    w.sid(*n);
                    w.u8(*k);
                }
                Write::HandOut(m, h) => {
                    w.sid(*m);
                    w.hand_out(h);
                }
                Write::Defined(m, n)
                | Write::Bound(m, n)
                | Write::Rebound(m, n)
                | Write::ComputedRead(m, n) => {
                    w.sid(*m);
                    w.sid(*n);
                }
                Write::Sequence(m, n, v) => {
                    w.sid(*m);
                    w.sid(*n);
                    w.items(v);
                }
                Write::Declared(e, v, _) | Write::Attribute(e, v, _) => {
                    w.ent(*e);
                    w.items(v);
                }
                Write::UnreadCause(m, n, c) => {
                    w.sid(*m);
                    w.sid(*n);
                    w.u8(*c);
                }
                Write::ComputedLoad(m, s) => {
                    w.sid(*m);
                    w.text(s);
                }
                Write::RegistryCall(c) => w.registry_call(c),
                _ => unreachable!(),
            }
        }
    }
    let body = super::bindings::write(&mut w, work);
    (w.finish(), body)
}

pub(crate) type Spans = [Vec<(u32, u32)>; PASSES.len()];

pub type Page = BTreeMap<String, Vec<u8>>;

/// Each coverage lookup reads one sorted posting. The oracle expands
/// all four for comparison, never during a normal check.
pub(crate) type Membership = [Vec<(Sid, Sid)>; 4];

impl Link {
    pub(crate) fn covers(&self, field: usize, pair: (Sid, Sid)) -> bool {
        if let Some(postings) = &self.membership {
            return postings[field].binary_search(&pair).is_ok();
        }
        [
            &self.defined,
            &self.bound,
            &self.rebound_imports,
            &self.computed_reads,
        ][field]
            .contains(&pair)
    }
    pub fn view_counts(&self) -> (usize, usize, usize) {
        (
            self.bindings.as_ref().map_or(0, FxHashMap::len),
            self.defined.len()
                + self.bound.len()
                + self.rebound_imports.len()
                + self.computed_reads.len(),
            self.membership
                .as_ref()
                .map_or(0, |p| p.iter().map(Vec::len).sum()),
        )
    }

    /// Installs every writer's view, or with `wanted` (one flag per scope) only the flagged ones:
    /// a focused check reads the views of the modules its edges read alone
    /// (hoglint/focused/link.py). A scope left out gets no symbol, hand-out, binding or row, so
    /// its writer adds no candidate edge either.
    #[expect(
        clippy::too_many_lines,
        reason = "read the columns together in their encoded order"
    )]
    pub fn install_views(
        &mut self,
        pages: &[Page],
        bucket: fn(&str) -> usize,
        wanted: Option<&[bool]>,
    ) -> Result<(), String> {
        if wanted.is_some_and(|wanted| wanted.len() != self.scopes.len()) {
            return Err("a wanted flag per writer".into());
        }
        let mut directory = super::bindings::Directory::default();
        let it = &mut self.core.it;
        self.symbol_owners.clear();
        self.hand_outs.clear();
        self.computed_loads.clear();
        self.registry_calls.clear();
        self.limit_sites.clear();
        self.item_wrappers.clear();
        self.defined.clear();
        self.bound.clear();
        self.rebound_imports.clear();
        self.computed_reads.clear();
        self.sequences.clear();
        self.unread_causes.clear();
        let mut declared = FxHashMap::default();
        let mut attributes = FxHashMap::default();
        for name in KIND_NAMES {
            it.intern(name);
        }
        // Rows and facts already intern many names. Parallelize those
        // reads and insert just the absent strings in inventory order.
        let mut files = self
            .scopes
            .par_iter()
            .enumerate()
            .map(|(at, scope)| {
                if wanted.is_some_and(|wanted| !wanted[at]) {
                    return Ok(None);
                }
                let path = &self.core.facts.files[scope.file as usize].path;
                let data = pages[bucket(path)]
                    .get(path.as_ref())
                    .ok_or("missing writer view")?;
                let parsed = parse(data)?;
                let mut absent = Vec::new();
                let local = parsed
                    .strings
                    .iter()
                    .enumerate()
                    .map(|(i, &s)| {
                        it.get(s).unwrap_or_else(|| {
                            absent.push((i, s));
                            0
                        })
                    })
                    .collect();
                let r = Reader {
                    body: parsed.bytes,
                    at: parsed.body_at,
                    local,
                };
                Ok::<_, String>(Some((r, absent)))
            })
            .collect::<Result<Vec<_>, _>>()?;
        for (reader, absent) in files.iter_mut().flatten() {
            for &(i, name) in absent.iter() {
                reader.local[i] = it.intern(name);
            }
        }
        let mut columns = files
            .par_iter_mut()
            .zip(self.scopes.par_iter_mut())
            .map(|(file, scope)| {
                let Some((r, _)) = file else {
                    scope.qualnames.clear();
                    scope.in_function.clear();
                    return Ok((Vec::new(), Vec::new()));
                };
                let defs = r.len()?;
                scope.qualnames.clear();
                scope.in_function.clear();
                scope.qualnames.reserve(defs);
                scope.in_function.reserve(defs);
                for _ in 0..defs {
                    scope.qualnames.push(r.sid()?);
                    scope.in_function.push(r.u8()? != 0);
                }
                let count = r.len()?;
                let mut symbols = Vec::with_capacity(count);
                for _ in 0..count {
                    symbols.push((r.sid()?, r.u8()?));
                }
                let mut handed = Vec::new();
                for _ in 0..r.len()? {
                    handed.push((r.sid()?, r.hand_out()?));
                }

                Ok::<_, String>((symbols, handed))
            })
            .collect::<Result<Vec<_>, _>>()?;
        let n = columns.iter().map(|(names, _)| names.len()).sum();
        let mut symbols = Symbols::default();
        symbols.order.reserve(n);
        symbols.at.reserve(n);
        symbols.by_file.reserve(files.len());
        self.symbol_owners.reserve(files.len());
        for (_, handed) in &mut columns {
            self.hand_outs.extend(handed.drain(..));
        }
        let mut membership: Membership = Default::default();
        // Name slots and the coverage tables have independent
        // readers, but each must retain the inventory order.
        let ((), result) = rayon::join(
            || {
                for (scope, (names, _)) in self.scopes.iter().zip(columns) {
                    if !names.is_empty() {
                        self.symbol_owners
                            .entry(scope.module)
                            .or_default()
                            .push(scope.file);
                    }
                    for (id, kind) in names {
                        symbols.set(id, kind, scope.file);
                    }
                }
            },
            || {
                for (scope, file) in self.scopes.iter().zip(files) {
                    let Some((mut r, _)) = file else {
                        directory.skip();
                        continue;
                    };
                    for posting in &mut membership {
                        for _ in 0..r.len()? {
                            posting.push((r.sid()?, r.sid()?));
                        }
                    }
                    for table in [&mut self.sequences, &mut declared, &mut attributes] {
                        for _ in 0..r.len()? {
                            table.insert((r.sid()?, r.sid()?), r.items()?);
                        }
                    }
                    for _ in 0..r.len()? {
                        self.unread_causes.insert(
                            (r.sid()?, r.sid()?),
                            *UNREAD_CAUSES.get(r.u8()? as usize).ok_or("bad cause")?,
                        );
                    }
                    for _ in 0..r.len()? {
                        self.computed_loads.push((r.sid()?, r.text(it)?));
                    }
                    for _ in 0..r.len()? {
                        self.registry_calls.push(r.registry_call(it)?);
                    }
                    directory.read(
                        &mut r,
                        it,
                        scope.file,
                        scope.module,
                        self.hand_outs.contains_key(&scope.module),
                    )?;
                }
                Ok::<(), String>(())
            },
        );
        result?;
        self.symbols = symbols;
        self.projected = std::mem::take(&mut directory.projected);
        let (spans, bindings) = directory.finish()?;
        self.writer_spans = Some(spans);
        self.binding_sites.take();
        self.bindings = Some(bindings);
        membership.par_iter_mut().for_each(|rows| {
            rows.par_sort_unstable();
            rows.dedup();
        });
        self.membership = Some(membership);
        for (key, items) in declared.into_iter().chain(attributes) {
            self.sequences.entry(key).or_default().extend(items);
        }
        self.registry_calls.sort();

        Ok(())
    }
}
