//! Labels of paths with no link: what owners at report time read (D12 keeps owners out of
//! summaries, so a stored summary has no evaluator to ask). A module's label of one field is
//! computed when asked, from the config's assignments and zones and what a Python provider gives
//! the module's path, as the run's labels compute it (`labels.rs`).

use super::field_kind;
use super::labels::{
    Apart, Candidate, Cell, Field, Labels, NAMESPACE_PROBE, Origin, Sourced, Typed, namespace_paths,
};
use super::plan::{LabelPlan, ProviderValuePlan};
use rustc_hash::FxHashMap;

/// A directory without `__init__.py` that holds graph modules: its probe path and the modules
/// whose file lies directly inside it.
struct Directory {
    path: String,
    inside: Vec<String>,
}

pub struct PathLabels {
    labels: Labels,
    /// Each graph module's path.
    paths: FxHashMap<String, String>,
    /// The namespace directories by dotted name, found on the first read of a name outside the
    /// graph.
    directories: Option<FxHashMap<String, Directory>>,
}

impl PathLabels {
    pub fn new(text: &str, modules: Vec<String>, paths: Vec<String>) -> Result<PathLabels, String> {
        if modules.len() != paths.len() {
            return Err("a path per module".to_string());
        }
        let plan = LabelPlan::parse(text)?;
        let fields = plan
            .fields
            .iter()
            .map(|field| Field {
                name: field.name.clone(),
                kind: field_kind(&field.kind),
                on_symbol: field.on_symbol,
                provided: field.provided,
                domain: None,
            })
            .collect();
        let labels = Labels::compile(fields, &plan.assigns, &plan.zones, &[], &[], 0)?;
        Ok(PathLabels {
            labels,
            paths: modules.into_iter().zip(paths).collect(),
            directories: None,
        })
    }

    /// The label of module field `field` on `module`, as Python reads it:
    /// none where no source sets it or two set it apart, unknown on a directory whose files read
    /// it apart. `provided` is what a Python provider gives the module's path for the field.
    pub fn label(
        &mut self,
        field: &str,
        module: &str,
        provided: Option<&ProviderValuePlan>,
    ) -> Result<Typed, String> {
        let at = self
            .labels
            .fields
            .iter()
            .position(|spec| spec.name == field && !spec.on_symbol)
            .ok_or_else(|| format!("no module field {field}"))?;
        let cell = if let Some(path) = self.paths.get(module).cloned() {
            self.path_label(at, &path, provided)
        } else {
            self.directory_label(at, module)
        };
        Ok(cell.map_or(("none", Vec::new()), |cell| self.labels.typed(&cell)))
    }

    /// A field's label at a graph module's path, a provider's value among its candidates.
    fn path_label(
        &mut self,
        field: usize,
        path: &str,
        provided: Option<&ProviderValuePlan>,
    ) -> Option<Cell> {
        let (mut collected, _) = self.labels.path_candidates(path);
        let mut candidates: Vec<Sourced> = std::mem::take(&mut collected[field]);
        let spec = &self.labels.fields[field];
        if spec.provided
            && let Some(found) = provided
        {
            candidates.push((
                Candidate::of(&found.value, None, spec.kind),
                false,
                Origin::Given,
            ));
        }
        self.labels.resolve(field, &candidates).ok().flatten()
    }

    /// A field's label on a directory without `__init__.py`: that of
    /// a file directly inside it, unknown where two sources set it apart, two leaf zones claim
    /// the directory, or a module file directly inside reads it otherwise. A provider sets none.
    fn directory_label(&mut self, field: usize, module: &str) -> Option<Cell> {
        if self.labels.fields[field].provided {
            return None;
        }
        let directories = self
            .directories
            .get_or_insert_with(|| directories_of(&self.paths));
        let found = directories.get(module)?;
        let (path, inside) = (found.path.clone(), found.inside.clone());
        let (collected, zone_conflict) = self.labels.path_candidates(&path);
        let zone = self.labels.fields[field].kind == super::labels::FieldKind::Zone;
        let label = match self.labels.resolve(field, &collected[field]) {
            Ok(_) if zone && zone_conflict.is_some() => return Some(Cell::Unknown),
            Ok(label) => label,
            Err(Apart) => return Some(Cell::Unknown),
        };
        for other in inside {
            let own = self.paths[&other].clone();
            if self.path_label(field, &own, None) != label {
                return Some(Cell::Unknown);
            }
        }
        label
    }
}

/// The namespace directories of the graph modules, by dotted name.
fn directories_of(paths: &FxHashMap<String, String>) -> FxHashMap<String, Directory> {
    let mut modules: Vec<(&str, &str)> = paths
        .iter()
        .map(|(module, path)| (module.as_str(), path.as_str()))
        .collect();
    modules.sort_unstable();
    let names: Vec<&str> = modules.iter().map(|(module, _)| *module).collect();
    let files: Vec<&str> = modules.iter().map(|(_, path)| *path).collect();
    let (found, _) = namespace_paths(&files, &names);
    let mut by_directory: FxHashMap<&str, Vec<String>> = found
        .iter()
        .map(|(_, directory)| (directory.as_str(), Vec::new()))
        .collect();
    for (module, path) in &modules {
        let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
        if let Some(inside) = by_directory.get_mut(parent) {
            inside.push((*module).to_string());
        }
    }
    found
        .iter()
        .map(|(name, directory)| {
            let directory_record = Directory {
                path: format!("{directory}/{NAMESPACE_PROBE}"),
                inside: by_directory.remove(directory.as_str()).unwrap_or_default(),
            };
            (name.clone(), directory_record)
        })
        .collect()
}
