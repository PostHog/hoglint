//! An immutable page directory fixes the version each late read sees.
//! A writer may be retired concurrently. Never substitute a newer root.
use super::{Hash, PAGES, bucket, inflate};
use crate::invalid;
use crate::link::Link;
use pyo3::prelude::*;
use rusqlite::{Connection, OpenFlags};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::sync::Mutex;

struct Store {
    db: Connection,
    directory: Vec<Hash>,
    pages: HashMap<usize, HashMap<Hash, Hash>>,
}

impl Store {
    fn read(&self, sql: &str, digest: Hash) -> Result<Vec<u8>, String> {
        let data: Vec<u8> = self
            .db
            .prepare_cached(sql)
            .and_then(|mut s| s.query_row([&digest[..]], |row| row.get(0)))
            .map_err(|e| e.to_string())?;
        if Hash::from(Sha256::digest(&data)) != digest {
            return Err("candidate digest mismatch".into());
        }
        Ok(data)
    }
    fn body(&mut self, path: &str) -> Result<Vec<u8>, String> {
        let key = Hash::from(Sha256::digest(format!("candidate/{path}")));
        let i = bucket(&key);
        if !self.pages.contains_key(&i) {
            let page = self.read("SELECT body FROM pages WHERE digest=?", self.directory[i])?;
            if page.len() % 64 != 0 {
                return Err("invalid candidate page".into());
            }
            self.pages.insert(
                i,
                page.as_chunks::<64>()
                    .0
                    .iter()
                    .map(|p| {
                        (
                            p[..32].try_into().expect("key"),
                            p[32..].try_into().expect("digest"),
                        )
                    })
                    .collect(),
            );
        }
        let digest = *self.pages[&i].get(&key).ok_or("missing candidate writer")?;
        self.read("SELECT body FROM objects WHERE digest=?", digest)
    }
}

#[pymethods]
impl Link {
    fn close_candidates(&mut self) {
        self.inner.close_candidates();
    }
    fn candidate_counts(&self) -> (usize, usize, usize, usize) {
        self.inner.candidate_counts()
    }
    fn candidate_damage(&self) -> Option<String> {
        self.inner.candidate_damage()
    }
    fn open_candidates(
        &mut self,
        py: Python<'_>,
        path: &str,
        directory: Vec<Hash>,
    ) -> PyResult<()> {
        self.writable("opening candidates")?;
        if directory.len() != PAGES {
            return Err(invalid("wrong directory length"));
        }
        let db = Connection::open_with_flags(
            path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .map_err(invalid)?;
        db.busy_timeout(std::time::Duration::from_secs(1))
            .map_err(invalid)?;
        db.execute_batch("BEGIN; SELECT 1 FROM roots LIMIT 1")
            .map_err(invalid)?;
        let store = Mutex::new(Store {
            db,
            directory,
            pages: HashMap::new(),
        });
        py.detach(|| {
            self.inner.open_candidates(Box::new(move |path| {
                let data = store
                    .lock()
                    .map_err(|_| "candidate reader unavailable")?
                    .body(path)?;
                inflate(&data)
            }))
        })
        .map_err(invalid)
    }
    fn verify_traces(&mut self, mut traces: HashMap<String, Vec<u8>>) -> PyResult<()> {
        super::unpack(&mut traces).map_err(invalid)?;
        self.inner.verify_traces(&traces).map_err(invalid)
    }
}
