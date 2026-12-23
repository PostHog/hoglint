//! The symbol page of a focused index (hoglint/focused): what `SymbolFacts::new` and `kind_sets`
//! give over the index's link, kept with the index, so a focused check builds no class table over
//! the whole link. A check opens the page and makes again the rows of the classes the files of
//! its selection define: bases, decorators, frozen decorators, kinds. Every other row stays the
//! page's, and the check's patch writes the merged page back.
//!
//! That is exact while no row outside the selection depends on a row the check changed. `open`
//! refuses the page when a class outside the selection inherits a class whose bases changed, when
//! a class outside it asked whether a selection name is a class and the answer changed, when the
//! third-party bases changed, or when a kind takes core declarations with no base to inherit
//! (its members could be any symbol). The check then builds the facts over the whole link.

use super::shards::{Row, Shards, encode_rows};
use super::{SymbolFacts, class_rows};
use crate::link::Link;
use crate::link::intern::Sid;
use crate::link::paths::longest_prefix;
use crate::link::rules::delta::pages::{pack, unpack};
use crate::link::rules::plan::KindPlan;
use crate::link::rules::value::split_list;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

/// The declarations of a core symbol (`decl_name` of the link's symbol kinds).
const CORE_DECLS: [&str; 2] = ["function", "class"];

/// What building the class rows saw that the page keeps beside them (`class_rows`).
#[derive(Default)]
pub struct ClassTrace {
    /// Per module, the class owners its edges give a row.
    owners: BTreeMap<String, BTreeSet<String>>,
    /// Each name `base_names` asked `declared_class` of: the answer, and the owners it shaped.
    consulted: BTreeMap<String, (bool, BTreeSet<String>)>,
}

impl ClassTrace {
    pub(super) fn owner(&mut self, module: &str, owner: &str) {
        self.owners
            .entry(module.to_string())
            .or_default()
            .insert(owner.to_string());
    }

    pub(super) fn consult(&mut self, name: &str, declared: bool, owner: &str) {
        let entry = self.consulted.entry(name.to_string()).or_default();
        entry.0 = declared;
        entry.1.insert(owner.to_string());
    }
}

/// What every focused check reads beside the page: the digest of the third-party bases, per
/// module the class owners its edges give a row, and each name `base_names` asked about.
#[derive(Serialize, Deserialize, Default)]
struct Owners {
    outside: Vec<u8>,
    modules: BTreeMap<String, Vec<String>>,
    consulted: BTreeMap<String, (bool, Vec<String>)>,
}

impl Owners {
    fn of(link: &Link, trace: &ClassTrace) -> Owners {
        Owners {
            outside: outside_digest(link),
            modules: trace
                .owners
                .iter()
                .map(|(module, owners)| (module.clone(), owners.iter().cloned().collect()))
                .collect(),
            consulted: trace
                .consulted
                .iter()
                .map(|(name, (declared, owners))| {
                    (name.clone(), (*declared, owners.iter().cloned().collect()))
                })
                .collect(),
        }
    }
}

/// What a check that changes a class's bases reads: every name a row or a pack fact names as a
/// base, with the names that name it (`SymbolFacts::children`), sorted.
#[derive(Serialize, Deserialize, Default)]
struct Links {
    children: BTreeMap<String, Vec<String>>,
}

impl Links {
    fn of(facts: &SymbolFacts) -> Links {
        let mut children = BTreeMap::new();
        for (base, names) in &facts.children {
            let mut names = names.clone();
            names.sort_unstable();
            names.dedup();
            children.insert(base.clone(), names);
        }
        Links { children }
    }

    fn forget(&mut self, base: &str, owner: &str) {
        if let Some(names) = self.children.get_mut(base) {
            names.retain(|name| name != owner);
            if names.is_empty() {
                self.children.remove(base);
            }
        }
    }

    fn insert(&mut self, base: String, owner: &str) {
        let names = self.children.entry(base).or_default();
        if let Err(at) = names.binary_search_by(|name| name.as_str().cmp(owner)) {
            names.insert(at, owner.to_string());
        }
    }

    /// Err when a name outside `owners` inherits one of `moved`, at any depth: its kinds would
    /// change with no row of it made again.
    fn descendants_within(&self, moved: &[&str], owners: &BTreeSet<String>) -> Result<(), String> {
        let mut queue: Vec<&str> = moved.to_vec();
        let mut seen: FxHashSet<&str> = queue.iter().copied().collect();
        while let Some(name) = queue.pop() {
            for child in self.children.get(name).into_iter().flatten() {
                if !owners.contains(child) {
                    return Err(format!("{child} inherits {name}, whose bases changed"));
                }
                if seen.insert(child) {
                    queue.push(child);
                }
            }
        }
        Ok(())
    }
}

/// The digest of the link's third-party bases (`Link::outside_bases`), in name order.
fn outside_digest(link: &Link) -> Vec<u8> {
    let mut rows: Vec<(&String, &Vec<String>)> = link.outside_bases.iter().collect();
    rows.sort_unstable();
    let mut sha = Sha256::new();
    for (name, bases) in rows {
        sha.update(name.as_bytes());
        sha.update([0]);
        for base in bases {
            sha.update(base.as_bytes());
            sha.update([1]);
        }
        sha.update([2]);
    }
    sha.finalize().to_vec()
}

/// Whether `name` is one of `modules` or inside one.
fn within(name: &str, modules: &FxHashSet<&str>) -> bool {
    longest_prefix(name, |head| modules.contains(head).then_some(())).is_some()
}

/// `body` behind its sha256. The index keeps no digest of the page and its companions, and a
/// damaged name can still decode, so each carries its own.
fn seal(body: &[u8]) -> Vec<u8> {
    let mut sealed = Sha256::digest(body).to_vec();
    sealed.extend_from_slice(body);
    sealed
}

/// The body of a sealed value; None when a byte of it changed.
fn unseal(sealed: &[u8]) -> Option<&[u8]> {
    let (digest, body) = sealed.split_at_checked(32)?;
    (Sha256::digest(body).as_slice() == digest).then_some(body)
}

/// What a focused check's patch writes of the page: the page (None keeps the stored one), its
/// owners, and its links (None keeps the stored ones), each sealed.
pub struct Page {
    pub page: Option<Vec<u8>>,
    pub owners: Vec<u8>,
    pub links: Option<Vec<u8>>,
}

/// The page and its companions of facts built over the whole link with a trace.
pub(in crate::link::rules) fn built(
    link: &Link,
    facts: &SymbolFacts,
    kinds: &super::KindSets,
    trace: &ClassTrace,
) -> Result<Page, String> {
    Ok(Page {
        page: Some(seal(&facts.encode(kinds)?)),
        owners: seal(&pack(&Owners::of(link, trace))?),
        links: Some(seal(&pack(&Links::of(facts))?)),
    })
}

/// The index's page opened for one focused check, the selection's rows made again.
pub struct FocusSymbols {
    facts: SymbolFacts,
    kinds: super::KindSets,
    kind_names: Vec<String>,
    patch: Patch,
}

impl FocusSymbols {
    /// The names of the kinds the rows were made under, in plan order.
    pub(in crate::link::rules) fn kind_names(&self) -> &[String] {
        &self.kind_names
    }

    pub(in crate::link::rules) fn split(self) -> (SymbolFacts, super::KindSets, Patch) {
        (self.facts, self.kinds, self.patch)
    }
}

/// What the patch of a check that opened the page writes.
pub(in crate::link::rules) struct Patch {
    saved: Arc<Shards>,
    /// The rows made again, by owner; `present` holds those a page made from scratch would list.
    rows: Arc<FxHashMap<String, Row>>,
    present: FxHashSet<String>,
    owners: Owners,
    links: Option<Links>,
    changed: bool,
}

impl Patch {
    pub(in crate::link::rules) fn page(&self) -> Result<Page, String> {
        let page = if self.changed {
            let mut rows: Vec<(String, Row)> = self
                .saved
                .all_rows()
                .into_iter()
                .filter(|(name, _)| !self.rows.contains_key(name))
                .collect();
            rows.extend(
                self.rows
                    .iter()
                    .filter(|(name, _)| self.present.contains(*name))
                    .map(|(name, row)| (name.clone(), row.clone())),
            );
            rows.sort_unstable_by(|a, b| a.0.cmp(&b.0));
            Some(seal(&encode_rows(&rows)?))
        } else {
            None
        };
        let links = match &self.links {
            Some(links) => Some(seal(&pack(links)?)),
            None => None,
        };
        Ok(Page {
            page,
            owners: seal(&pack(&self.owners)?),
            links,
        })
    }
}

/// The kinds `name` holds and whether its kind is unknown, as `kind_sets` gives them, read
/// through `view`: the page with the selection's rows made again.
fn kinds_of(
    view: &SymbolFacts,
    link: &Link,
    kinds: &[KindPlan],
    classed: &[&KindPlan],
    name: &str,
) -> (Vec<usize>, bool) {
    let has = SymbolFacts::has(link, name);
    let (ancestors, complete) = view.ancestors(link, name);
    let mut found = Vec::new();
    for (at, kind) in kinds.iter().enumerate() {
        let member = if kind.subclass_of.iter().any(|target| target == name) {
            true
        } else if kind.subclass_of.is_empty() {
            has && SymbolFacts::decl(link, name) == kind.decl
                && view.kind_tests_pass(link, kind, name)
        } else {
            has && kind
                .subclass_of
                .iter()
                .any(|target| ancestors.contains(target.as_str()))
                && view.kind_tests_pass(link, kind, name)
        };
        if member {
            found.push(at);
        }
    }
    let unknown = !classed.is_empty()
        && found.is_empty()
        && has
        && !complete
        && classed
            .iter()
            .any(|kind| view.kind_tests_pass(link, kind, name));
    (found, unknown)
}

fn open_page(page: &[u8]) -> Option<Arc<Shards>> {
    let (facts, _) = SymbolFacts::open(unseal(page)?.to_vec())?;
    facts.shards()
}

/// Opens the index's page over `link` for a check that linked the files of `modules` (its
/// selection): the rows of their classes made again from the link, every other row the page's.
/// The link must hold the selection's edges and symbols, and those of every module their inherit
/// edges name, with its edge index built. Err says why the page cannot serve this check exactly.
#[expect(
    clippy::too_many_lines,
    reason = "the steps of one overlay, sharing the rows they make"
)]
pub fn open(
    link: &Link,
    page: &[u8],
    owners: &[u8],
    links: &[u8],
    modules: &[String],
    kinds: &[KindPlan],
) -> Result<FocusSymbols, String> {
    if let Some(kind) = kinds.iter().find(|kind| {
        kind.subclass_of.is_empty()
            && (kind.decl.is_empty() || CORE_DECLS.contains(&kind.decl.as_str()))
    }) {
        return Err(format!("kind {} takes core declarations", kind.name));
    }
    let saved = open_page(page).ok_or("the symbol page does not open")?;
    let mut model: Owners = unseal(owners)
        .and_then(unpack)
        .ok_or("the class owners do not open")?;
    if model.outside != outside_digest(link) {
        return Err("the third-party bases changed".into());
    }
    let selected: FxHashSet<&str> = modules.iter().map(String::as_str).collect();
    let ids: Vec<Sid> = modules
        .iter()
        .filter_map(|module| link.core.it.get(module))
        .collect();
    let mut trace = ClassTrace::default();
    let rows = class_rows(link, Some(&ids), Some(&mut trace));
    // Every owner the selection gave a row before or gives one now.
    let mut owners: BTreeSet<String> = trace.owners.values().flatten().cloned().collect();
    for module in modules {
        owners.extend(model.modules.get(module).into_iter().flatten().cloned());
    }
    for (name, (declared, askers)) in &model.consulted {
        if !within(name, &selected) || SymbolFacts::declared_class(link, name) == *declared {
            continue;
        }
        if let Some(asker) = askers.iter().find(|asker| !owners.contains(*asker)) {
            return Err(format!(
                "{asker} names {name}, which changed whether it is a class"
            ));
        }
    }
    // Bases as `SymbolFacts::new` gives them: the inherit rows, else the third-party bases.
    let new_bases = |name: &str| -> Vec<String> {
        rows.bases
            .get(name)
            .or_else(|| link.outside_bases.get(name))
            .cloned()
            .unwrap_or_default()
    };
    let old_bases = |name: &str| -> Vec<String> {
        saved
            .get(name)
            .map_or_else(Vec::new, |row| row.bases.clone())
    };
    let moved: Vec<&str> = owners
        .iter()
        .map(String::as_str)
        .filter(|name| old_bases(name) != new_bases(name))
        .collect();
    let mut patched_links = None;
    if !moved.is_empty() {
        let mut found: Links = unseal(links)
            .and_then(unpack)
            .ok_or("the class links do not open")?;
        for owner in &owners {
            for base in old_bases(owner) {
                found.forget(&base, owner);
            }
        }
        for owner in &owners {
            let facts: Vec<String> = split_list(SymbolFacts::fact(link, owner, "bases"))
                .into_iter()
                .map(str::to_string)
                .collect();
            for base in new_bases(owner).into_iter().chain(facts) {
                found.insert(base, owner);
            }
        }
        found.descendants_within(&moved, &owners)?;
        patched_links = Some(found);
    }
    let mut made: FxHashMap<String, Row> = FxHashMap::default();
    let mut present: FxHashSet<String> = FxHashSet::default();
    for owner in &owners {
        let name = owner.as_str();
        if rows.bases.contains_key(name)
            || link.outside_bases.contains_key(name)
            || rows.decorators.contains_key(name)
            || rows.frozen_by.contains_key(name)
        {
            present.insert(owner.clone());
        }
        made.insert(
            owner.clone(),
            Row {
                bases: new_bases(name),
                decorators: rows.decorators.get(name).cloned().unwrap_or_default(),
                frozen: rows.frozen_by.get(name).cloned().unwrap_or_default(),
                kinds: Vec::new(),
                unknown: false,
            },
        );
    }
    // Kinds read the ancestry, so they are made once every owner's bases are.
    let view = SymbolFacts {
        saved: Some(saved.clone()),
        overlay: Some(Arc::new(made.clone())),
        ..SymbolFacts::default()
    };
    let classed: Vec<&KindPlan> = kinds
        .iter()
        .filter(|kind| !kind.subclass_of.is_empty())
        .collect();
    for owner in &owners {
        let (found, unknown) = kinds_of(&view, link, kinds, &classed, owner);
        if !found.is_empty() || unknown {
            present.insert(owner.clone());
        }
        let row = made.get_mut(owner).expect("a row per owner");
        row.kinds = found;
        row.unknown = unknown;
    }
    let changed = owners.iter().any(|owner| match saved.get(owner) {
        Some(old) => !present.contains(owner) || *old != made[owner.as_str()],
        None => present.contains(owner),
    });
    for module in modules {
        model.modules.remove(module);
    }
    for (module, found) in &trace.owners {
        model
            .modules
            .insert(module.clone(), found.iter().cloned().collect());
    }
    model.consulted.retain(|_, (_, askers)| {
        askers.retain(|asker| !owners.contains(asker));
        !askers.is_empty()
    });
    for (name, (declared, askers)) in &trace.consulted {
        let entry = model.consulted.entry(name.clone()).or_default();
        entry.0 = *declared;
        entry.1.extend(askers.iter().cloned());
        entry.1.sort_unstable();
        entry.1.dedup();
    }
    let made = Arc::new(made);
    Ok(FocusSymbols {
        facts: SymbolFacts {
            saved: Some(saved.clone()),
            overlay: Some(made.clone()),
            ..SymbolFacts::default()
        },
        kinds: super::KindSets {
            saved: Some(saved.clone()),
            overlay: Some(made.clone()),
            ..super::KindSets::default()
        },
        kind_names: kinds.iter().map(|kind| kind.name.clone()).collect(),
        patch: Patch {
            saved,
            rows: made,
            present,
            owners: model,
            links: patched_links,
            changed,
        },
    })
}

#[cfg(test)]
mod tests {
    use super::super::KindSets;
    use super::{BTreeSet, FxHashMap, FxHashSet, Links, Owners, Patch, Row};
    use super::{encode_rows, open_page, seal, within};
    use std::sync::Arc;

    fn names(found: &[&str]) -> Vec<String> {
        found.iter().map(|name| (*name).to_string()).collect()
    }

    fn row(kinds: &[usize], unknown: bool) -> Row {
        Row {
            bases: names(&["base.Base"]),
            kinds: kinds.to_vec(),
            unknown,
            ..Row::default()
        }
    }

    #[test]
    fn a_name_is_within_its_module_and_the_packages_above_it() {
        let modules: FxHashSet<&str> = ["shop.models"].into_iter().collect();
        assert!(within("shop.models.Order", &modules));
        assert!(within("shop.models", &modules));
        assert!(!within("shop.modelsx.Order", &modules));
        assert!(!within("shop", &modules));
    }

    #[test]
    fn a_subclass_the_selection_does_not_own_refuses_the_page() {
        let links = Links {
            children: [
                ("a.Base".to_string(), names(&["a.Middle"])),
                ("a.Middle".to_string(), names(&["b.Leaf"])),
            ]
            .into_iter()
            .collect(),
        };
        let owned: BTreeSet<String> = names(&["a.Base", "a.Middle"]).into_iter().collect();
        let found = links.descendants_within(&["a.Base"], &owned);
        assert_eq!(
            found,
            Err("b.Leaf inherits a.Middle, whose bases changed".to_string())
        );
        let every: BTreeSet<String> = names(&["a.Base", "a.Middle", "b.Leaf"])
            .into_iter()
            .collect();
        assert_eq!(links.descendants_within(&["a.Base"], &every), Ok(()));
    }

    #[test]
    fn a_patched_page_is_the_page_of_its_merged_rows() {
        let page = [
            ("m.A".to_string(), row(&[0], false)),
            ("m.B".to_string(), row(&[0, 1], false)),
            ("m.C".to_string(), row(&[], true)),
        ];
        let saved = open_page(&seal(&encode_rows(&page).expect("a page"))).expect("opens");
        // B loses a kind, C goes, D comes.
        let made: FxHashMap<String, Row> = [
            ("m.B".to_string(), row(&[1], false)),
            ("m.C".to_string(), Row::default()),
            ("m.D".to_string(), row(&[0], false)),
        ]
        .into_iter()
        .collect();
        let made = Arc::new(made);
        let kinds = KindSets {
            saved: Some(saved.clone()),
            overlay: Some(made.clone()),
            ..KindSets::default()
        };
        assert_eq!(kinds.members(Some(0)), names(&["m.A", "m.D"]));
        assert_eq!(kinds.members(None), Vec::<String>::new());
        assert_eq!(kinds.conflicts(), Vec::<String>::new());
        assert_eq!(kinds.get("m.B"), Some(&vec![1]));
        let patch = Patch {
            saved,
            rows: made,
            present: ["m.B".to_string(), "m.D".to_string()].into_iter().collect(),
            owners: Owners::default(),
            links: None,
            changed: true,
        };
        let merged = [
            ("m.A".to_string(), row(&[0], false)),
            ("m.B".to_string(), row(&[1], false)),
            ("m.D".to_string(), row(&[0], false)),
        ];
        let written = patch.page().expect("a page");
        let merged = seal(&encode_rows(&merged).expect("a page"));
        assert_eq!(written.page, Some(merged));
        assert_eq!(written.links, None);
    }

    #[test]
    fn a_page_with_a_changed_byte_does_not_open() {
        let rows: Vec<(String, Row)> = (0..40)
            .map(|n| (format!("m.C{n:02}"), row(&[n % 3], n % 5 == 0)))
            .collect();
        let page = seal(&encode_rows(&rows).expect("a page"));
        assert!(open_page(&page).is_some());
        // Every byte: the digest, the row blocks, the directory and the footer.
        for at in 0..page.len() {
            let mut damaged = page.clone();
            damaged[at] ^= 1;
            assert!(open_page(&damaged).is_none(), "byte {at}");
        }
        for end in 0..page.len() {
            assert!(open_page(&page[..end]).is_none(), "cut at {end}");
        }
    }
}
