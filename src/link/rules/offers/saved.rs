//! Retain accepted bindings per covered export module. Validate rejected
//! imports and missing origin packages too, then merge in current order.
use super::{ExportInputs, Link, Met, Offer, Offers, Rules, binds_handed};
use crate::link::intern::Sid;
use crate::link::rules::{env::Cx, inputs::Stamp};
use rustc_hash::FxHashMap;
use serde::{Deserialize, Serialize};
use std::hash::Hash;

#[derive(Serialize, Deserialize)]
struct Batch {
    key: [u8; 32],
    names: Vec<(String, String, String)>,
}
fn digest(cx: Cx<'_>, inputs: &ExportInputs, m: Sid, at: u32) -> [u8; 32] {
    let mut stamp = Stamp::default();
    let group = |at: u32| {
        (
            cx.path_at(Some(at)),
            cx.rules
                .group_field
                .map(|g| &cx.rules.values[g][at as usize]),
        )
    };
    group(at).hash(&mut stamp);
    for (i, b) in inputs.imports_of(m).iter().enumerate() {
        stamp.binding(cx, b, i);
        cx.link
            .hand_outs
            .get(&m)
            .map(|h| binds_handed(h, b))
            .hash(&mut stamp);
        for dst in &b.targets {
            cx.module_at(dst.m).map(group).hash(&mut stamp);
        }
    }
    stamp.key()
}
impl Rules {
    pub fn refresh_offers(
        &self,
        link: &Link,
        previous: &[u8],
    ) -> Result<(Vec<u8>, usize, usize), String> {
        if self.touch
            || !self.rules.iter().any(
                |r| matches!(&r.kind,crate::link::rules::RuleKind::Judge(j) if j.offered.is_some()),
            )
        {
            return Ok((Vec::new(), 0, 0));
        }
        let met = Met::default();
        let cx = self.cx(link, &met)?;
        let inputs = self
            .export_inputs
            .get_or_init(|| ExportInputs::read(self, link));
        let mut old: std::collections::BTreeMap<String, Batch> =
            crate::link::rules::delta::pages::unpack(previous).unwrap_or_default();
        let mut next = std::collections::BTreeMap::new();
        let mut by_origin = FxHashMap::<(Sid, Sid), Vec<Offer>>::default();
        let mut dirty = 0;
        for (export, covered) in inputs.covered().iter().enumerate() {
            for &(m, at) in covered {
                let name = format!("{export}:{}", cx.text(m));
                let key = if self.journal.valid
                    && !self.journal.refresh_labels()
                    && self.path_updates == 0
                    && !self.journal.rebuilt
                    && !self.journal.dirty.contains(&m)
                    && self.group_field.is_none_or(|i| {
                        self.labels.fields[i]
                            .domain
                            .as_ref()
                            .is_none_or(|d| d.selector.is_none())
                    })
                    && let Some(batch) = old.get(&name)
                {
                    batch.key
                } else {
                    digest(cx, inputs, m, at)
                };
                let batch = if let Some(batch) = old.remove(&name).filter(|b| b.key == key) {
                    batch
                } else {
                    dirty += 1;
                    let mut names = Vec::new();
                    Offers::each(self, link, inputs, &met, (export, m, at), |a, b, c| {
                        names.push((
                            cx.text(a).to_owned(),
                            cx.text(b).to_owned(),
                            cx.text(c).to_owned(),
                        ));
                    });
                    Batch { key, names }
                };
                for (origin, symbol, alias) in &batch.names {
                    let id = |name: &str| cx.it().get(name).ok_or("lost offer name");
                    let offers = by_origin.entry((id(origin)?, id(symbol)?)).or_default();
                    let alias = id(alias)?;
                    if !offers.iter().any(|o| o.module == m && o.name == alias) {
                        offers.push(Offer {
                            module: m,
                            at,
                            name: alias,
                        });
                    }
                }
                next.insert(name, batch);
            }
        }
        let total = next.len();
        let state = if dirty > 0 || !old.is_empty() {
            crate::link::rules::delta::pages::pack(&next)?
        } else {
            Vec::new()
        };
        let _ = self.offers.set(Offers::finish(link, by_origin, met));
        Ok((state, dirty, total))
    }
}
