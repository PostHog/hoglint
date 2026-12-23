//! Pack queries the link answers from its own rows, so no pack decodes whole records to find
//! its candidates (D23).

use super::Link;
use super::intern::{EMPTY, Sid};
use super::resolve::{Binding, Core, Ent, HitKind, absolute_import};
use super::scope::Lookup;
use crate::strings::leading_attrs;
use rustc_hash::{FxHashMap, FxHashSet};

/// A `uses` row whose chain reaches a class among the query's targets.
pub struct UseHit {
    pub scope: u32,
    pub at: i32,
    pub line: u32,
    pub col: u32,
    pub count: u32,
    pub found: Lookup,
}

/// `a or b` for optional names: an empty name counts as absent, as in Python.
pub(crate) fn named(first: Option<Sid>, fallback: Sid) -> Sid {
    first.filter(|&s| s != EMPTY).unwrap_or(fallback)
}

impl Link {
    /// Those of `roots` a first-party import binds anywhere in the file of scope `index`. A name
    /// that only third-party imports bind cannot lead into first-party code.
    fn first_party_roots(&mut self, index: usize, roots: &FxHashSet<Sid>) -> FxHashSet<Sid> {
        let facts = self.core.facts.clone();
        let scope = &self.scopes[index];
        let (file, module, is_package) = (scope.file as usize, scope.module, scope.is_package);
        let it = &mut self.core.it;
        let star = it.intern("*");
        let mut out = FxHashSet::default();
        for row in &facts.files[file].imports {
            let Some(name) = row.name else {
                let Some(target) = row.target else {
                    continue;
                };
                let head = it.head(target);
                let bound = named(row.asname, head);
                if roots.contains(&bound) && self.first_party.contains(&head) {
                    out.insert(bound);
                }
                continue;
            };
            let bound = named(row.asname, name);
            if !roots.contains(&bound) || name == star {
                continue;
            }
            let Some(source) = absolute_import(it, module, is_package, row.target, row.level)
            else {
                continue;
            };
            if self.first_party.contains(&it.head(source)) {
                out.insert(bound);
            }
        }
        out
    }

    /// `import a.b` then `a.b.Model.objects`: every `uses` row with attributes whose root a
    /// first-party import binds, and whose chain resolves to a class among `targets` with at
    /// least one attribute resolved past the root. In scope order, then row order.
    pub fn uses_to(&mut self, targets: &FxHashSet<Ent>) -> Vec<UseHit> {
        self.uses_in(targets, 0..self.scopes.len(), None)
    }

    pub fn uses_in(
        &mut self,
        targets: &FxHashSet<Ent>,
        owners: impl Iterator<Item = usize>,
        mut origins: Option<&mut FxHashSet<Ent>>,
    ) -> Vec<UseHit> {
        let facts = self.core.facts.clone();
        let mut out = Vec::new();
        for index in owners {
            let file = &facts.files[self.scopes[index].file as usize];
            let rows: Vec<_> = file.uses.iter().filter(|row| row.attrs != EMPTY).collect();
            if rows.is_empty() {
                continue;
            }
            self.ensure_scope(index);
            let roots = rows.iter().map(|row| row.root).collect();
            let bound = self.first_party_roots(index, &roots);
            for row in rows {
                if !bound.contains(&row.root) {
                    continue;
                }
                let attrs = leading_attrs(self.core.it.s(row.attrs));
                let names = attrs.matches('.').count();
                let chain = format!("{}{attrs}", self.core.it.s(row.root));
                let chain = self.core.it.intern(&chain);
                let (found, rest) = self.core.chain_lookup(
                    &self.settings.names,
                    &mut self.scopes[index],
                    chain,
                    row.scope,
                    row.line,
                );
                let Some(hit) = found.hit else {
                    continue;
                };
                if self.core.kind(hit) != HitKind::Class || rest.len() == names {
                    continue;
                }
                let origin = self.core.origin(hit);
                if let Some(keys) = origins.as_mut() {
                    keys.insert(origin);
                }
                if !targets.contains(&origin) {
                    continue;
                }
                out.push(UseHit {
                    scope: index as u32,
                    at: row.scope,
                    line: row.line,
                    col: row.col,
                    count: row.count,
                    found,
                });
            }
        }
        out
    }

    /// Reusing resolver entries produced without a trace would hide the
    /// dependencies of the first asker. Borrow the existing string ids and
    /// module index but keep query caches private to this discovery batch.
    pub fn discovery<T>(&mut self, work: impl FnOnce(&mut Self) -> T) -> T {
        let core = &mut self.core;
        let mut clean = Core::new(
            std::mem::take(&mut core.it),
            core.facts.clone(),
            std::mem::take(&mut core.namer),
            std::mem::take(&mut core.index),
        );
        clean.rec.on = true;
        std::mem::swap(core, &mut clean);
        let result = work(self);
        std::mem::swap(&mut self.core, &mut clean);
        self.core.it = clean.it;
        self.core.namer = clean.namer;
        self.core.index = clean.index;
        result
    }

    pub fn local_subclasses(&mut self, module: Sid, qualified: Sid) -> Vec<Ent> {
        let core = &mut self.core;
        if !core.index.path_of.get(&module).is_some_and(|&file| {
            core.facts.files[file as usize]
                .defs
                .iter()
                .any(super::facts::Def::is_class)
        }) {
            return Vec::new();
        }
        let Some(id) = core.table(module) else {
            return Vec::new();
        };
        let classes: Vec<_> = core
            .table_at(id)
            .names
            .iter()
            .filter(|(_, binding)| matches!(binding, Binding::Class(_, false)))
            .map(|(s, _)| Ent { m: module, s })
            .collect();
        classes
            .into_iter()
            .filter(|&class| core.is_subclass(class, qualified))
            .collect()
    }

    /// Paths identify current contributors. Module keys also subscribe
    /// absent names, shadowed modules and namespace prefixes to relisting.
    pub fn resolution_reads(&self, owner: usize, module: Sid, site: Option<u32>) -> Vec<String> {
        let core = &self.core;
        let mut sources = Vec::new();
        if let Some(i) = site {
            sources.push(core.facts.files[i as usize].path.to_string());
        }
        for m in std::iter::once(module).chain(core.rec.trace(owner).map(|(_, m, _)| m)) {
            sources.push(format!("\0module/{}", core.it.s(m)));
            for &file in core
                .index
                .path_of
                .get(&m)
                .into_iter()
                .chain(core.index.stub_of.get(&m))
            {
                sources.push(core.facts.files[file as usize].path.to_string());
            }
        }
        sources.sort_unstable();
        sources.dedup();
        sources
    }

    pub fn discovery_reads(&self, owner: usize) -> Vec<String> {
        let scope = &self.scopes[owner];
        self.resolution_reads(owner, scope.module, Some(scope.file))
    }

    pub fn aggregate_in(
        &mut self,
        owner: usize,
        targets: &FxHashSet<Ent>,
        origins: &mut FxHashSet<Ent>,
    ) -> Vec<UseHit> {
        // Module lookups retain hit ids belonging to the original resolver.
        let saved = std::mem::take(&mut self.scopes[owner].module_lookups);
        let out = self.uses_in(targets, std::iter::once(owner), Some(origins));
        self.scopes[owner].module_lookups = saved;
        out
    }

    /// `from x import name` rows of the analyzed files by imported name: (file, row index) in
    /// fact order, then row order.
    pub fn imports_by_name(&self) -> FxHashMap<Sid, Vec<(u32, u32)>> {
        let mut out: FxHashMap<Sid, Vec<(u32, u32)>> = FxHashMap::default();
        for scope in &self.scopes {
            let rows = &self.core.facts.files[scope.file as usize].imports;
            for (at, row) in rows.iter().enumerate() {
                if let Some(name) = row.name {
                    out.entry(name).or_default().push((scope.file, at as u32));
                }
            }
        }
        out
    }

    /// The module each import of a file names, in row order: `import a.b` names a.b, `from a
    /// import b` names a.b. A relative import that climbs out of the repo names nothing.
    pub fn imported_modules(&mut self, file: usize) -> Vec<Sid> {
        let facts = self.core.facts.clone();
        let Some(&scope) = self.scope_of_file.get(&(file as u32)) else {
            return Vec::new();
        };
        let scope = &self.scopes[scope as usize];
        let (module, is_package) = (scope.module, scope.is_package);
        let it = &mut self.core.it;
        let mut out = Vec::new();
        for row in &facts.files[file].imports {
            let Some(name) = row.name else {
                out.extend(row.target);
                continue;
            };
            if let Some(source) = absolute_import(it, module, is_package, row.target, row.level) {
                out.push(it.join(source, name));
            }
        }
        out
    }
}
