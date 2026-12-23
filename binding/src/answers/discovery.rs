//! Discovery can ask about a previously unseen spelling. Retain all
//! terminal spellings in source order, independent of which packs ran.
//! The parent pages are keyed by file so insertion never shifts stored ids.
use super::{Link, Page, VIEWS, open_view, read_shards, view_bucket, view_bytes};
use crate::invalid;
use hoglint_facts::link::Link as Core;
use pyo3::prelude::*;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

#[derive(Default)]
pub(crate) struct Directory {
    by_file: Vec<Entry>,
    imports: Option<FxHashMap<String, Vec<(u32, u32)>>>,
    pub(crate) probes: usize,
    pub(crate) changes: Vec<(String, Vec<u8>)>,
}
#[derive(Default)]
struct Entry {
    mentions: bool,
    class: bool,
    uses: bool,
    rows: [Vec<u8>; 3],
    modules: Vec<u8>,
}

fn column<'a>(out: &mut Vec<u8>, words: impl Iterator<Item = &'a str>) {
    let start = out.len();
    out.extend_from_slice(&[0; 4]);
    for word in words {
        out.extend_from_slice(&(word.len() as u32).to_le_bytes());
        out.extend_from_slice(word.as_bytes());
    }
    let size = (out.len() - start - 4) as u32;
    out[start..start + 4].copy_from_slice(&size.to_le_bytes());
}
fn encode(link: &Core, i: usize) -> Vec<u8> {
    let f = &link.core.facts.files[i];
    let it = &link.core.it;
    let mut out = vec![u8::from(link.core.facts.has_rows(i, "mentions"))];
    out[0] |= u8::from(f.defs.iter().any(hoglint_facts::link::facts::Def::is_class)) << 1;
    out[0] |= u8::from(!f.imports.is_empty() && f.uses.iter().any(|r| r.attrs != 0)) << 2;
    column(
        &mut out,
        f.calls
            .iter()
            .map(|r| r.callee.rsplit('.').next().unwrap_or_default()),
    );
    column(
        &mut out,
        f.callees
            .iter()
            .map(|r| it.s(r.text).rsplit('.').next().unwrap_or_default()),
    );
    column(
        &mut out,
        f.imports.iter().map(|r| r.name.map_or("", |s| it.s(s))),
    );
    // A finish step needs the names imported by a previously handed
    // callback. Keep the inputs of absolute_import, including relative
    // levels, in the same writer bucket as the spelling posting.
    let imports = f
        .imports
        .iter()
        .map(|r| (r.target.map(|s| it.s(s)), r.level, r.name.map(|s| it.s(s))))
        .collect::<Vec<_>>();
    serde_json::to_writer(&mut out, &imports).expect("import names");
    out
}
fn decode(data: &[u8]) -> Result<Entry, String> {
    let (&mentions, mut rest) = data.split_first().ok_or("short queries")?;
    let mut entry = Entry {
        mentions: mentions & 1 != 0,
        class: mentions & 2 != 0,
        uses: mentions & 4 != 0,
        ..Default::default()
    };
    for column in &mut entry.rows {
        let bytes = super::field(&mut rest)?;
        *column = bytes.to_vec();
    }
    if !rest.starts_with(b"[") || !rest.ends_with(b"]") {
        return Err("invalid import names".into());
    }
    entry.modules = rest.to_vec();
    Ok(entry)
}
fn key(i: usize) -> String {
    format!("query/{i}")
}

type Import<'a> = (Option<&'a str>, u32, Option<&'a str>);
impl Directory {
    pub(super) fn cold(link: &Core) -> Vec<(String, Vec<u8>)> {
        let mut pages = vec![Page::new(); VIEWS];
        for scope in &link.scopes {
            let i = scope.file as usize;
            let name = &link.core.facts.files[i].path;
            pages[view_bucket(name)].insert(name.to_string(), encode(link, i));
        }
        pages
            .into_par_iter()
            .enumerate()
            .map(|(i, page)| (key(i), view_bytes(&page)))
            .collect()
    }
    pub(crate) fn imported(&self, link: &mut Core, file: usize) -> PyResult<Vec<String>> {
        let Some(&owner) = link.scope_of_file.get(&(file as u32)) else {
            return Ok(Vec::new());
        };
        let scope = &link.scopes[owner as usize];
        let it = &mut link.core.it;
        let mut result = Vec::new();

        let imports: Vec<Import<'_>> =
            serde_json::from_slice(&self.by_file[file].modules).map_err(invalid)?;
        for (target, level, name) in imports {
            let Some(name) = name else {
                result.extend(target.map(str::to_owned));
                continue;
            };
            let module = target.map(|s| it.intern(s));
            if let Some(base) = hoglint_facts::link::resolve::absolute_import(
                it,
                scope.module,
                scope.is_package,
                module,
                level,
            ) {
                let name = it.intern(name);
                let full = it.join(base, name);
                result.push(it.s(full).to_owned());
            }
        }
        Ok(result)
    }

    pub(crate) fn mentions(&self, i: usize) -> bool {
        self.by_file[i].mentions
    }
    // A class query follows the primary file, which can differ from
    // the owner when two files have the same module. An unindexed
    // external module always needs the ordinary resolver.
    pub(crate) fn candidate(&self, link: &Core, owner: usize, class: bool) -> Option<u32> {
        let scope = &link.scopes[owner];
        if class {
            let &file = link.core.index.path_of.get(&scope.module)?;
            (!link.scope_of_file.contains_key(&file) || self.by_file[file as usize].class)
                .then_some(file)
        } else {
            self.by_file[scope.file as usize].uses.then_some(scope.file)
        }
    }

    /// One reverse posting per imported name. Multiple questions in
    /// the same check share it, including previously absent names.
    pub(crate) fn importing(&mut self, names: &[String]) -> PyResult<Vec<(u32, u32)>> {
        self.probes += 1;
        if self.imports.is_none() {
            let mut postings: FxHashMap<String, Vec<(u32, u32)>> = FxHashMap::default();
            for (file, entry) in self.by_file.iter().enumerate() {
                let mut words = entry.rows[2].as_slice();
                let mut index = 0;
                while !words.is_empty() {
                    let name = std::str::from_utf8(super::field(&mut words).map_err(invalid)?)
                        .map_err(invalid)?;
                    if !name.is_empty() {
                        let row = (file as u32, index);
                        if let Some(rows) = postings.get_mut(name) {
                            rows.push(row);
                        } else {
                            postings.insert(name.to_owned(), vec![row]);
                        }
                    }
                    index += 1;
                }
            }
            self.imports = Some(postings);
        }
        let postings = self.imports.as_ref().expect("import index");
        let mut hits = names
            .iter()
            .filter_map(|s| postings.get(s))
            .flatten()
            .copied()
            .collect::<Vec<_>>();
        hits.sort_unstable();
        hits.dedup();
        Ok(hits)
    }
    pub(crate) fn hits(&self, kind: usize, names: &[String]) -> Vec<(u32, usize)> {
        let wanted: FxHashSet<_> = names.iter().map(String::as_bytes).collect();
        self.by_file
            .par_iter()
            .enumerate()
            .flat_map_iter(|(file, entry)| {
                let mut words = entry.rows[kind].as_slice();
                let wanted = &wanted;
                std::iter::from_fn(move || {
                    (!words.is_empty()).then(|| super::field(&mut words).expect("encoded term"))
                })
                .enumerate()
                .filter_map(move |(pos, name)| {
                    (!name.is_empty() && wanted.contains(name)).then_some((file as u32, pos))
                })
            })
            .collect()
    }
}

#[pymethods]
impl Link {
    fn prepare_queries(&mut self, py: Python<'_>) {
        self.queries.changes = py.detach(|| Directory::cold(&self.inner));
    }
    /// The query shards with the dirty writers' rows patched in. With `partial` (a focused check,
    /// whose run asks no pack query) only the shards a dirty writer sits in are read: the
    /// directory then holds their writers alone, and `changes` is what a whole read gives.
    #[pyo3(signature = (reader, dirty, partial=false))]
    fn patch_queries(
        &mut self,
        py: Python<'_>,
        reader: &Bound<'_, PyAny>,
        dirty: BTreeSet<String>,
        partial: bool,
    ) -> PyResult<usize> {
        if self.sparse() {
            self.inner.resume_consumers();
        }
        let mut shards = vec![!partial; VIEWS];
        for path in &dirty {
            shards[view_bucket(path)] = true;
        }
        let (data, bytes) = read_shards(reader, &shards, key, "missing query shard")?;
        let link = &self.inner;
        let mut patches = vec![Vec::new(); VIEWS];
        for path in dirty {
            let row = self
                .file_of
                .get(&path)
                .filter(|id| link.scope_of_file.contains_key(id))
                .map(|&id| encode(link, id as usize));
            patches[view_bucket(&path)].push((path, row));
        }
        self.queries = py
            .detach(|| {
                let mut changes = Vec::new();
                let parts = data
                    .par_iter()
                    .zip(patches)
                    .enumerate()
                    .map(|(i, (bytes, patch))| {
                        let Some(bytes) = bytes else {
                            return Ok((None, Vec::new()));
                        };
                        let mut page = open_view(i, bytes)?;
                        let mut changed = false;
                        for (path, row) in patch {
                            if let Some(row) = row {
                                if page.get(&path) != Some(&row) {
                                    page.insert(path, row);
                                    changed = true;
                                }
                            } else {
                                changed |= page.remove(&path).is_some();
                            }
                        }
                        let change = changed.then(|| (key(i), view_bytes(&page)));
                        let entries = page
                            .into_iter()
                            .map(|(name, data)| {
                                let id = *self.file_of.get(&name).ok_or("stale query owner")?;
                                Ok((id, decode(&data)?))
                            })
                            .collect::<Result<Vec<_>, String>>()?;
                        Ok((change, entries))
                    })
                    .collect::<Result<Vec<_>, String>>()?;
                let mut slots: Vec<_> = (0..link.core.facts.files.len()).map(|_| None).collect();
                for (change, entries) in parts {
                    changes.extend(change);
                    for (id, entry) in entries {
                        slots[id as usize] = Some(entry);
                    }
                }
                if !partial && link.scopes.iter().any(|s| slots[s.file as usize].is_none()) {
                    return Err("missing query owner".to_string());
                }
                Ok(Directory {
                    by_file: slots.into_iter().map(Option::unwrap_or_default).collect(),
                    changes,
                    ..Directory::default()
                })
            })
            .map_err(invalid)?;
        Ok(bytes)
    }
}
