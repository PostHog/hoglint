//! Stable fingerprints for rule subscriptions. A change to a module's own
//! candidates need not change what an incoming edge observes about it.
use super::env::Cx;
use sha2::{Digest, Sha256};
use std::hash::{Hash, Hasher};

/// A stored subscription key: the digest of a stamp's bytes.
pub(super) type Key = [u8; 32];

#[derive(Default)]
pub(super) struct Stamp(pub(super) Vec<u8>);
impl Hasher for Stamp {
    fn write(&mut self, data: &[u8]) {
        self.0.extend_from_slice(data);
    }
    fn finish(&self) -> u64 {
        unreachable!("the stamp retains the complete byte sequence")
    }
}
impl Stamp {
    /// The key a stamp is stored and compared under.
    pub(super) fn key(self) -> Key {
        Sha256::digest(self.0).into()
    }

    pub(super) fn binding(
        &mut self,
        cx: Cx<'_>,
        b: &crate::link::answer::bindings::Binding,
        position: usize,
    ) {
        (
            cx.text(b.kind),
            position,
            cx.text(b.surface),
            b.res.name(),
            b.context,
            b.names.len(),
        )
            .hash(self);
        for &name in &b.names {
            cx.text(name).hash(self);
        }
        b.targets.len().hash(self);
        for t in &b.targets {
            (cx.text(t.m), cx.text(t.s)).hash(self);
        }
    }
    pub(super) fn edge(&mut self, cx: Cx<'_>, id: u32, local: usize) {
        let link = cx.link;
        let e = &link.edges;
        (
            cx.text(e.kind_of(id)),
            local,
            cx.text(e.surface_of(id)),
            e.res_of(id).name(),
            e.ctx_of(id),
            cx.text(link.site_of(id).1),
        )
            .hash(self);
        for targets in [e.targets_of(id), e.via_of_id(id)] {
            targets.len().hash(self);
            for t in targets {
                (cx.text(t.m), cx.text(t.s)).hash(self);
            }
        }
        for &(k, v) in e.attrs_with(id) {
            (cx.text(k), cx.text(v)).hash(self);
        }
        0_u8.hash(self);
    }
}
