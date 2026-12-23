//! A registered item can live outside the writer that found it.
//! Keep all contributing owners for each sorted site or wrapper pair.
use super::{FileWork, Write};
use crate::link::{Link, produce::LimitSite};
use std::collections::{BTreeMap, BTreeSet};

type Owners<T> = BTreeMap<T, BTreeSet<String>>;

#[derive(Default, serde::Serialize, serde::Deserialize)]
pub struct Limits {
    sites: Owners<LimitSite>,
    wrappers: Owners<(String, String)>,
}

fn retract<T: Ord>(rows: &mut Owners<T>, dirty: &BTreeSet<String>) {
    rows.retain(|_, owners| {
        owners.retain(|name| !dirty.contains(name));
        !owners.is_empty()
    });
}
impl Limits {
    fn add(&mut self, owner: &str, work: &FileWork) {
        for op in work.segments.iter().flat_map(|s| &s.ops) {
            let owners = match op {
                Write::LimitSite(site) | Write::ItemSite(_, site) => {
                    self.sites.entry(site.clone()).or_default()
                }
                Write::ItemWrapper(file, wrapper) => self
                    .wrappers
                    .entry((file.clone(), wrapper.clone()))
                    .or_default(),
                _ => continue,
            };
            owners.insert(owner.to_owned());
        }
    }
}
impl Link {
    pub fn all_limits(&self) -> Result<Limits, String> {
        let mut state = Limits::default();
        for (scope, slot) in self.scopes.iter().zip(&self.work) {
            state.add(
                &self.core.facts.files[scope.file as usize].path,
                slot.as_ref().ok_or("missing limit owner")?,
            );
        }
        Ok(state)
    }
    pub fn patch_limits(
        &mut self,
        mut state: Limits,
        dirty: &BTreeSet<String>,
        encode: impl FnOnce(&Limits) -> Result<Vec<u8>, String>,
    ) -> Result<Vec<u8>, String> {
        retract(&mut state.sites, dirty);
        retract(&mut state.wrappers, dirty);
        for (scope, slot) in self.scopes.iter().zip(&self.work) {
            let name = &self.core.facts.files[scope.file as usize].path;
            if dirty.contains(name.as_ref()) {
                state.add(name, slot.as_ref().ok_or("missing limit owner")?);
            }
        }
        let bytes = encode(&state)?;
        self.limit_sites = state.sites.into_keys().collect();
        self.item_wrappers = state.wrappers.into_keys().collect();
        Ok(bytes)
    }
}
