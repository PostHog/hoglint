//! The modules a focused judgment labels (`Rules::from_focus`): what the edges of a few source
//! modules read, and nothing else. A focused check (hoglint/focused) judges only the edges of the
//! commit's files, so every other module needs no label.
//!
//! A module's place decides how an endpoint resolves: `name_owner` takes the longest dotted prefix
//! that is a labelled module or a namespace directory. So the set holds every graph module that is
//! a dotted prefix of a name an edge reads, and for each namespace directory such a name passes,
//! the modules directly inside it and one module below it, so `namespace_paths` finds the
//! directory again among the labelled modules alone. Every module's graph ancestors are in it too,
//! or `namespace_paths` would take an unlabelled package for a namespace directory.

use super::export::{binds_handed, module_scope_imports};
use super::labels::namespace_paths;
use crate::link::Link;
use crate::link::intern::Sid;
use crate::link::scope::Res;
use rustc_hash::{FxHashMap, FxHashSet};

/// What the focus reads of hand-outs. Over a link with every view installed that is the link
/// itself (`LinkHandOuts`). Before that, a focused check reads the hand-outs of the modules it
/// has not installed from its index (hoglint/focused/link.py), so it can install only the views
/// the focus needs.
pub trait HandOuts {
    /// The names the handed module-scope imports of `module` target, as `Focus::handed` reads
    /// them; none when it hands out nothing.
    fn handed(&self, module: Sid) -> Vec<String>;
    /// Every module with hand-outs, outside `skip`, one of whose handed module-scope imports
    /// targets a module of `origins`, in any order.
    fn offering(&self, origins: &FxHashSet<Sid>, skip: &FxHashSet<Sid>) -> Vec<Sid>;
}

/// The link's own hand-outs and module-scope imports.
pub struct LinkHandOuts<'l> {
    link: &'l Link,
    kinds: Vec<Sid>,
}

impl<'l> LinkHandOuts<'l> {
    pub fn new(link: &'l Link) -> LinkHandOuts<'l> {
        let kinds = ["import", "rebind"]
            .iter()
            .filter_map(|kind| link.kind_sid(kind))
            .collect();
        LinkHandOuts { link, kinds }
    }

    /// (target module, target name) of each target of each handed module-scope import of
    /// `module`, kinds in order: what the index keeps of a module's hand-outs. None when the
    /// module hands out nothing.
    pub fn records(&self, module: Sid) -> Option<Vec<(String, String)>> {
        let link = self.link;
        let found = link.hand_outs.get(&module)?;
        let mut out = Vec::new();
        for &kind in &self.kinds {
            for binding in module_scope_imports(link, kind, module) {
                if !binds_handed(found, &binding) {
                    continue;
                }
                for target in &binding.targets {
                    out.push((
                        link.core.it.s(target.m).to_string(),
                        link.core.ent_text(*target),
                    ));
                }
            }
        }
        Some(out)
    }
}

impl HandOuts for LinkHandOuts<'_> {
    fn handed(&self, module: Sid) -> Vec<String> {
        self.records(module)
            .unwrap_or_default()
            .into_iter()
            .map(|(_, name)| name)
            .collect()
    }

    fn offering(&self, origins: &FxHashSet<Sid>, skip: &FxHashSet<Sid>) -> Vec<Sid> {
        let link = self.link;
        let mut out = Vec::new();
        for (&module, found) in &link.hand_outs {
            if skip.contains(&module) {
                continue;
            }
            let offers = self.kinds.iter().any(|&kind| {
                module_scope_imports(link, kind, module)
                    .iter()
                    .any(|binding| {
                        binds_handed(found, binding)
                            && binding
                                .targets
                                .iter()
                                .any(|target| origins.contains(&target.m))
                    })
            });
            if offers {
                out.push(module);
            }
        }
        out
    }
}

/// The graph modules by name, and per namespace directory its modules.
struct Graph<'l> {
    by_name: FxHashMap<&'l str, Sid>,
    /// Per namespace directory name: the modules directly inside it, and the first module below it.
    namespaces: FxHashMap<String, (Vec<Sid>, Option<Sid>)>,
}

impl<'l> Graph<'l> {
    fn read(link: &'l Link, modules: &[Sid], files: &[u32]) -> Graph<'l> {
        let it = &link.core.it;
        let names: Vec<&str> = modules.iter().map(|module| it.s(*module)).collect();
        let paths: Vec<&str> = files
            .iter()
            .map(|file| &*link.core.facts.files[*file as usize].path)
            .collect();
        let (directories, _) = namespace_paths(&paths, &names);
        let mut namespaces: FxHashMap<String, (Vec<Sid>, Option<Sid>)> = FxHashMap::default();
        let mut by_directory: FxHashMap<&str, &str> = FxHashMap::default();
        for (name, directory) in &directories {
            namespaces.insert(name.clone(), (Vec::new(), None));
            by_directory.insert(directory.as_str(), name.as_str());
        }
        for ((module, name), path) in modules.iter().zip(&names).zip(&paths) {
            let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
            if let Some(namespace) = by_directory.get(parent)
                && let Some(found) = namespaces.get_mut(*namespace)
            {
                found.0.push(*module);
            }
            for (dot, _) in name.match_indices('.') {
                if let Some(found) = namespaces.get_mut(&name[..dot])
                    && found.1.is_none()
                {
                    found.1 = Some(*module);
                }
            }
        }
        Graph {
            by_name: names.iter().copied().zip(modules.iter().copied()).collect(),
            namespaces,
        }
    }
}

/// The set being built: modules in, and the names whose prefixes were added.
struct Focus<'g, 'l> {
    graph: &'g Graph<'l>,
    link: &'l Link,
    modules: FxHashSet<Sid>,
    seen: FxHashSet<String>,
}

impl Focus<'_, '_> {
    /// Every graph module that is a dotted prefix of `name` (`name` included), with its own
    /// prefixes, and the modules a namespace prefix needs.
    fn name(&mut self, name: &str) {
        if name.is_empty() || !self.seen.insert(name.to_string()) {
            return;
        }
        let (graph, link) = (self.graph, self.link);
        let mut end = name.len();
        loop {
            let head = &name[..end];
            if let Some(&module) = graph.by_name.get(head) {
                self.modules.insert(module);
            }
            if let Some((inside, below)) = graph.namespaces.get(head) {
                for &module in inside.iter().chain(below) {
                    self.name(link.core.it.s(module));
                }
            }
            match head.rfind('.') {
                Some(dot) => end = dot,
                None => break,
            }
        }
    }

    fn module(&mut self, module: Sid) {
        let link = self.link;
        self.name(link.core.it.s(module));
    }

    /// The names the hand-outs of `module` come from, as `Rules::handed_from` reads them.
    fn handed(&mut self, module: Sid, hand_outs: &dyn HandOuts) {
        for name in hand_outs.handed(module) {
            self.name(&name);
        }
    }

    /// The names edge `id` reads in every role: its origins, its surface and its via hops.
    fn edge(&mut self, id: u32, origins: &mut FxHashSet<Sid>) {
        let link = self.link;
        let edges = &link.edges;
        for target in edges.targets_of(id) {
            self.name(&link.core.ent_text(*target));
            self.name(link.core.it.s(target.m));
            if edges.res_of(id) == Res::Resolved {
                origins.insert(target.m);
            }
        }
        self.name(link.core.it.s(edges.surface_of(id)));
        for hop in edges.via_of_id(id) {
            self.name(&link.core.ent_text(*hop));
        }
    }
}

/// The modules a focused judgment of the edges of `sources` labels, in graph order (`modules`
/// is the graph's, `files` their files). The link's edge index must be built; the sources'
/// edges and the modules a name reads need no view, the hand-outs come from `hand_outs`.
pub(super) fn focus_modules(
    link: &Link,
    modules: &[Sid],
    files: &[u32],
    sources: &[Sid],
    hand_outs: &dyn HandOuts,
) -> Vec<Sid> {
    let graph = Graph::read(link, modules, files);
    let mut focus = Focus {
        graph: &graph,
        link,
        modules: FxHashSet::default(),
        seen: FxHashSet::default(),
    };
    let mut origins: FxHashSet<Sid> = FxHashSet::default();
    for &source in sources {
        focus.module(source);
        for id in link.index.source_rows(source) {
            focus.edge(id, &mut origins);
        }
    }
    // The destinations' hand-outs and the sources' own (`dst.exported`, `src.handout_zones`).
    let read: Vec<Sid> = focus.modules.iter().copied().collect();
    for module in read {
        focus.handed(module, hand_outs);
    }
    // The export modules that offer an origin the edges target (`Offers::read`), with their
    // own hand-outs.
    let offering = hand_outs.offering(&origins, &focus.modules);
    for module in offering {
        focus.module(module);
        focus.handed(module, hand_outs);
    }
    modules
        .iter()
        .copied()
        .filter(|module| focus.modules.contains(module))
        .collect()
}
