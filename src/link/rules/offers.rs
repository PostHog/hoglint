//! The exact offer of an edge: an export that hands the edge's origin object to the edge's source
//! under a public name. A rule with `offered` words each row with the first one and keeps its rows
//! by it, so a rule can tell a use that bypasses an export of the very same object
//! (`facade-bypass` in the `PostHog` preset) from a use that no export covers.
//!
//! An export module hands out an origin when it binds it by a module-scope import or rebind to a
//! name it hands out (`Link::hand_outs`), and the origin belongs to the export module's own
//! package (`[roles] group`; with no group role, the same `within` root): a product's facade
//! offers that product's objects, also one an assignment gives the product from outside its
//! directory, and never another product's. Whether the export reaches the source is the export's
//! own `exported` judgment, audience included.
//!
//! An edge that names a whole module (`from products.billing import logic`) is offered what an
//! export offers of that module's own names, the first by name: core makes no reference edge for a
//! function read through such a module (`logic.charge()`), so the import is the only row that can
//! carry the bypass.

use super::Rules;
use super::env::{Cx, Endpoint, Env, Symbol};
use super::export::{ExportInputs, binds_handed};
use super::labels::Cell;
use crate::link::Link;
use crate::link::intern::{EMPTY, Sid};
use crate::link::scope::Res;
use rustc_hash::FxHashMap;

/// One export module's public name for an origin.
struct Offer {
    module: Sid,
    at: u32,
    name: Sid,
}

/// Every export module's public names, by the origin `(module, name)` they hand out, in export
/// order, then module name order, then import order; and per origin module, the names an export
/// hands out, sorted.
pub struct Offers {
    by_origin: FxHashMap<(Sid, Sid), Vec<Offer>>,
    by_module: FxHashMap<Sid, Vec<Sid>>,
}

/// Whether modules `origin` and `export` are of one package: the same text label of the group
/// field, else, with no group role, what `same_root` says.
fn same_package(rules: &Rules, origin: u32, export: u32, same_root: impl Fn() -> bool) -> bool {
    let Some(field) = rules.group_field else {
        return same_root();
    };
    rules.read_module_field(field, origin);
    rules.read_module_field(field, export);
    let values = &rules.values[field];
    matches!(
        (&values[origin as usize], &values[export as usize]),
        (Cell::Text(a), Cell::Text(b)) if a == b
    )
}

impl Offers {
    pub fn read(rules: &Rules, link: &Link, inputs: &ExportInputs) -> Offers {
        let binds = link.core.it.get("binds");
        let edges = &link.edges;
        let mut by_origin: FxHashMap<(Sid, Sid), Vec<Offer>> = FxHashMap::default();
        for (export, covered) in inputs.covered().iter().enumerate() {
            let paths = &rules.exports[export];
            for &(module, at) in covered {
                let Some(found) = link.hand_outs.get(&module) else {
                    continue;
                };
                let root = paths.within_root(rules.module_path(link, at));
                for &id in inputs.imports_of(module) {
                    if edges.res_of(id) == Res::Unresolved || !binds_handed(link, found, id) {
                        continue;
                    }
                    let Some(name) = edges
                        .attrs_with(id)
                        .find(|&&(key, _)| Some(key) == binds)
                        .map(|&(_, value)| value)
                    else {
                        continue;
                    };
                    if link.core.it.s(name).starts_with('_') {
                        continue;
                    }
                    for target in edges.targets_of(id) {
                        if target.s == EMPTY {
                            continue;
                        }
                        let Some(&origin_at) = rules.module_at.get(&target.m) else {
                            continue;
                        };
                        if !same_package(rules, origin_at, at, || {
                            paths.within_root(rules.module_path(link, origin_at)) == root
                        }) {
                            continue;
                        }
                        let offers = by_origin.entry((target.m, target.s)).or_default();
                        if !offers.iter().any(|o| o.module == module && o.name == name) {
                            offers.push(Offer { module, at, name });
                        }
                    }
                }
            }
        }
        let mut by_module: FxHashMap<Sid, Vec<Sid>> = FxHashMap::default();
        for &(module, name) in by_origin.keys() {
            by_module.entry(module).or_default().push(name);
        }
        let it = &link.core.it;
        for names in by_module.values_mut() {
            names.sort_by(|a, b| it.s(*a).cmp(it.s(*b)));
        }
        Offers {
            by_origin,
            by_module,
        }
    }

    /// The first public name, as `module.name`, that an export hands to edge `id`'s source for
    /// one of the edge's origins, or for a name of a module the edge names as a whole; None when
    /// no export does.
    pub fn of(&self, cx: Cx<'_>, id: u32, src: Endpoint<'_>) -> Option<String> {
        let edges = &cx.link.edges;
        if edges.res_of(id) != Res::Resolved {
            return None;
        }
        for target in edges.targets_of(id) {
            let names = if target.s == EMPTY {
                self.by_module.get(&target.m).map_or(&[][..], Vec::as_slice)
            } else {
                std::slice::from_ref(&target.s)
            };
            for &name in names {
                if let Some(found) = self.offer(cx, id, src, (target.m, name)) {
                    return Some(found);
                }
            }
        }
        None
    }

    /// The first public name of `origin` that an export hands to edge `id`'s source.
    fn offer(&self, cx: Cx<'_>, id: u32, src: Endpoint<'_>, origin: (Sid, Sid)) -> Option<String> {
        for offer in self.by_origin.get(&origin)? {
            let door = Endpoint {
                module: Some(offer.module),
                at: Some(offer.at),
                symbol: Symbol::Inside(offer.module, offer.name),
                path: cx.path_at(Some(offer.at)),
                external: None,
                unresolved: false,
                scope: "",
            };
            if Env::new(cx, Some(id), src, door).hands_to_source(&door) {
                return Some(format!("{}.{}", cx.text(offer.module), cx.text(offer.name)));
            }
        }
        None
    }
}
