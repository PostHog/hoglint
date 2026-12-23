//! Physical order changes independently of a relation's input digest.
//! Rebind only positive addresses. The core side needs span lengths,
//! never a frozen source list or a clean edge payload.
use super::{Key, Part};
use crate::link::{Link, answer::PASSES};
use rustc_hash::FxHashMap;
use sha2::{Digest, Sha256};

use crate::link::address::{PackIndex, Writer, WriterAddress as Address, writer};
use std::sync::Arc;
#[derive(Default)]
pub(super) struct Book {
    starts: Vec<(u32, Writer)>,
    spans: FxHashMap<Writer, (u32, u32)>,
    packs: Arc<PackIndex>,
    core: u32,
    pub(super) scanned: usize,
}

impl Book {
    fn span(&mut self, link: &Link, file: u32, pass: u8, count: u32) {
        if count == 0 {
            return;
        }
        let path = &link.core.facts.files[file as usize].path;
        let key = writer(&[path, PASSES[pass as usize]]);
        self.starts.push((self.core, key));
        self.spans.insert(key, (self.core, count));
        self.core += count;
    }
    pub(super) fn new(link: &Link) -> Self {
        let mut book = Self::default();
        if let Some(spans) = &link.writer_spans {
            for (p, files) in spans.iter().enumerate() {
                for &(file, count) in files {
                    book.span(link, file, p as u8, count);
                }
            }
        } else {
            for p in 0..PASSES.len() as u8 {
                for (scope, slot) in link.scopes.iter().zip(&link.work) {
                    if let Some(s) = slot.as_ref().and_then(|w| w.segment(p)) {
                        book.span(link, scope.file, p, s.rows.1 - s.rows.0);
                    }
                }
            }
        }
        let edges = &link.edges;
        if book.core as usize != edges.core_len() {
            // The unrecorded evaluator has no writer journal.
            book = Self::default();
            book.scanned = edges.core_len();
            for run in edges
                .rows
                .chunk_by(|a, b| a.file == b.file && a.pass == b.pass)
            {
                book.span(link, run[0].file, run[0].pass, run.len() as u32);
            }
        }
        book.packs = Arc::clone(edges.pack_index(&link.core.it));
        book
    }

    pub(super) fn address(&self, id: u32) -> Address {
        if id >= self.core {
            return self.packs.address(id - self.core);
        }
        let at = self.starts.partition_point(|(start, _)| *start <= id);
        let (start, key) = self.starts[at - 1];
        (key, id - start)
    }
    fn resolve(&self, (key, ordinal): &Address) -> Option<u32> {
        if let Some((start, count)) = self.spans.get(key) {
            return (ordinal < count).then(|| start + ordinal);
        }
        self.packs.slot(&(*key, *ordinal)).map(|at| self.core + at)
    }
}

impl Part {
    // Bind addresses to the source input stamp. Physical positions are
    // deliberately absent: the current site is read under the new handle.
    pub(super) fn seal(&self, name: &str) -> Key {
        if self.addresses.is_empty() {
            return Key::default();
        }
        let mut sha = Sha256::new();
        sha.update(self.key);
        sha.update(name.as_bytes());
        for (writer, ordinal) in &self.addresses {
            sha.update(writer);
            sha.update(ordinal.to_le_bytes());
        }
        sha.finalize().into()
    }
    pub(super) fn bind(&self, name: &str, book: &Book) -> Option<Vec<u32>> {
        let n = self.addresses.len() as u32;
        if self.guard != self.seal(name)
            || self.rows.iter().any(|(_, row, _)| row.edge >= n)
            || self.kept.iter().any(|(_, row)| row.id >= n)
            || self.stored.pairs.iter().any(|(_, p)| p.0 >= n)
        {
            return None;
        }
        self.addresses
            .iter()
            .map(|addr| book.resolve(addr))
            .collect()
    }
}
