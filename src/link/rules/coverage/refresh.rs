//! Incremental coverage refresh. Reuse complete ordered runs of path inputs.
//! Unknown reasons, list registration and location precedence deliberately
//! stay with the original evaluator.
use super::{Contributions, Cover, CoverInputs, Kept, Required, required_with_contributions};
use crate::link::rules::{
    Rules,
    env::{Cx, EntityEnv, Role},
    inputs::Key,
    staged::class_truth,
    value::Truth,
};
use rustc_hash::{FxHashMap, FxHashSet, FxHasher};
use sha2::{Digest, Sha256};
use std::hash::{Hash, Hasher};

type Paths = Vec<(String, u32, Option<String>)>;

#[derive(Default, serde::Serialize, serde::Deserialize)]
struct Cache {
    positives: Vec<Vec<(String, Truth)>>,
    paths: Vec<(Key, Paths)>,
}

struct Update<'a> {
    cx: Cx<'a>,
    old: FxHashMap<Key, Paths>,
    next: Cache,
    rebuild: usize,
    hit: usize,
    rows: Contributions,
    late: Paths,
    out: Required,
}

impl Update<'_> {
    /// The graph modules a module cover's selection does not make false, in graph order.
    fn members(&self, cover: &Cover) -> Vec<(String, Truth)> {
        let Cover::Modules { selection, .. } = cover else {
            return Vec::new();
        };
        let mut result = Vec::new();
        for (at, &m) in self.cx.rules.modules.iter().enumerate() {
            let env = EntityEnv::of(self.cx, Some((m, at as u32)), None, None);
            let truth = class_truth(selection, &env, self.cx.rules.touch);
            if truth != Truth::False {
                result.push((self.cx.text(m).to_owned(), truth));
            }
        }
        result
    }

    fn evaluate(
        &mut self,
        cover: &Cover,
        slot: u32,
        ids: Option<Vec<u32>>,
        kept: Vec<Kept>,
        members: Option<&[(String, Truth)]>,
    ) -> Paths {
        self.rebuild += 1;
        let mut parts = Contributions::default();
        if let Some(names) = members {
            let places = names
                .iter()
                .filter_map(|(name, truth)| self.cx.module_named(name).map(|(_, i)| (i, *truth)))
                .collect();
            parts.selection = Some(places);
        }
        let required = required_with_contributions(
            self.cx,
            std::slice::from_ref(cover),
            &vec![ids],
            &[kept],
            Some(&mut parts),
        );
        self.out.incomplete.extend(
            required
                .incomplete
                .into_iter()
                .map(|(r, _, n, t)| (r, slot, n, t)),
        );
        for row in &mut parts.paths {
            row.1 = slot;
        }
        parts.paths
    }

    fn partition(&mut self, slot: u32, cover: &Cover, kept: &[Kept]) {
        let mut begin = 0;
        let mut seen = FxHashSet::default();
        let mut i = 0;
        let mut bytes = Vec::new();
        let link = self.cx.link;
        let edges = &link.edges;
        while i < kept.len() {
            let id = kept[i].id;
            let name = self.cx.text(link.module_of_edge(id));
            let mut boundary = FxHasher::default();
            name.hash(&mut boundary);
            let mut append = |s: &str| {
                bytes.extend_from_slice(s.as_bytes());
                bytes.push(255);
            };
            append(name);
            append(link.path_of_edge(id));
            append(self.cx.text(edges.surface_of(id)));
            append(edges.res_of(id).name());
            for ends in [edges.targets_of(id), edges.via_of_id(id)] {
                for end in ends {
                    append(self.cx.text(end.m));
                    append(self.cx.text(end.s));
                }
                append("");
            }
            // Membership of a namespace can change without any edge changing.
            let mut record = |dst: &crate::link::rules::env::Endpoint| {
                let key = (
                    dst.module.map(|m| self.cx.text(m)),
                    dst.path,
                    dst.external.is_some(),
                    dst.unresolved,
                );
                serde_json::to_writer(&mut bytes, &key).unwrap();
                if dst.path.is_none_or(str::is_empty) && dst.external.is_none() {
                    serde_json::to_writer(&mut bytes, &self.cx.namespace_files(dst)).unwrap();
                }
            };
            record(&self.cx.src_endpoint(id));
            let mut ends = Vec::new();
            for role in [Role::Origin, Role::Surface, Role::Via] {
                self.cx.dst_endpoints(id, role, &mut ends);
                for dst in &ends {
                    record(dst);
                }
            }
            while i < kept.len() && kept[i].id == id {
                bytes.extend_from_slice(&kept[i].target.to_le_bytes());
                bytes.push(kept[i].truth as u8);
                i += 1;
            }
            bytes.push(254);
            if i < kept.len()
                && (i - begin < 64 || !boundary.finish().is_multiple_of(128) && i - begin < 512)
            {
                continue;
            }
            bytes.extend_from_slice(&slot.to_le_bytes());
            let key: Key = Sha256::digest(&bytes).into();
            let before = self.out.incomplete.len();
            let paths = if let Some(paths) = self.old.remove(&key) {
                self.hit += 1;
                paths
            } else {
                self.evaluate(cover, slot, None, kept[begin..i].to_vec(), None)
            };
            for row in &paths {
                if seen.insert(row.0.clone()) {
                    self.rows.paths.push(row.clone());
                }
            }
            // Incomplete rows need their order and wording too. Re-read
            // this cover next time if it had any.
            if before == self.out.incomplete.len() {
                self.next.paths.push((key, paths));
            }
            bytes.clear();
            begin = i;
        }
    }
}

impl Rules {
    pub(in crate::link::rules) fn cover_delta(
        cx: Cx,
        covers: &[Cover],
        inputs: CoverInputs,
        kept: Vec<Vec<Kept>>,
        p: &mut crate::link::rules::Prepared,
    ) -> Result<Required, String> {
        let old: Cache = crate::link::rules::delta::pages::unpack(&p.previous).unwrap_or_default();
        let mut u = Update {
            cx,
            old: old.paths.into_iter().collect(),
            next: Cache::default(),
            rebuild: 0,
            hit: 0,
            rows: Contributions::default(),
            late: Vec::new(),
            out: Required::default(),
        };
        for (i, (cover, edges)) in covers.iter().zip(kept).enumerate() {
            let slot = i as u32;
            let members = u.members(cover);
            if matches!(cover, Cover::Edges { items: false, .. }) {
                u.partition(slot, cover, &edges);
            } else {
                let selected = matches!(cover, Cover::Modules { .. }).then_some(members.as_slice());
                let paths = u.evaluate(cover, slot, inputs[i].clone(), edges, selected);
                if matches!(cover, Cover::Modules { location: true, .. }) {
                    u.late.extend(paths);
                } else {
                    u.rows.paths.extend(paths);
                }
            }
        }
        u.rows.paths.extend(u.late);

        u.rows.paths.sort_by(|a, b| a.0.cmp(&b.0));
        u.rows.paths.dedup_by(|a, b| a.0 == b.0);
        u.out.paths = u.rows.paths;
        p.next = crate::link::rules::delta::pages::pack(&u.next)?;
        p.hits = u.hit;
        p.rebuilt = u.rebuild;
        Ok(u.out)
    }
}
