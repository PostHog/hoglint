//! What `explain`, a conflict's words and Python's entity reads take from the labels: each label
//! with the config entry that set it (D44, D168), and entity selectors and values read at entities
//! Python names. Python words what comes back; nothing here judges a rule.

use super::Rules;
use super::conflicts::{Conflict, Met};
use super::env::{Cx, EntityEnv};
use super::labels::{Candidate, Cell, Origin, Part, Settled, Sourced, Typed};
use super::plan::{NodePlan, ProviderValuePlan, check_columns};
use super::refs_of;
use super::selector::{Compiler, Reading, Resolve, evaluate};
use super::strings::RuleStrings;
use super::value::{Truth, Value, render};
use crate::link::Link;
use crate::link::intern::Sid;

/// The words of a conflict: (what, entity, field, parts). What: "field" (a module's or a
/// symbol's field that sources set apart, the parts each candidate of the pool), "zones" (leaf
/// zones that all claim a path, the entity the path, the parts the zones' names) or "kind" (a
/// name two kinds hold, the parts the kinds' names). A name's part is ("name", name, "").
pub type ConflictWords = (&'static str, String, String, Vec<Part>);

/// Why a field reads what `explain` shows: "label" (a source set it; the source names it),
/// "apart" (the files directly inside a directory without `__init__.py` read it apart), "failed"
/// (its provider failed), "domain" (inside its domain, nothing sets it) or "outside".
pub type ExplainedRow = (String, Typed, &'static str, String);

/// What `explain` shows of a module's labels: each module field, the zones it hands out names
/// from when it is an export module and a zone field exists, and its registry with the
/// registry's lifecycle.
pub struct Explained {
    pub rows: Vec<ExplainedRow>,
    pub handout_zones: Option<Typed>,
    pub registry: Option<(String, Typed)>,
}

/// An entity Python reads: (module, symbol, subject), each optional.
pub type EntityName = (Option<String>, Option<String>, Option<String>);

fn name_part(name: &str) -> Part {
    ("name", name.to_string(), String::new())
}

/// A value as Python reads it (`Typed`); a list or contexts are not label values.
fn typed_value(value: &Value) -> Typed {
    match value {
        Value::Unknown => ("unknown", Vec::new()),
        Value::None => ("none", Vec::new()),
        Value::Text(text) => ("text", vec![text.to_string()]),
        Value::Bool(flag) => ("bool", vec![if *flag { "True" } else { "False" }.into()]),
        Value::Zone(zone) => ("zone", vec![zone.name.clone()]),
        other => (
            "set",
            other
                .members()
                .into_iter()
                .map(|item| item.to_string())
                .collect(),
        ),
    }
}

impl Rules {
    /// The words of a conflict found or met (`Conflict`). A module's provider conflict gives one
    /// entry per provider-set field its sources set apart.
    pub fn conflict_words(
        &self,
        link: &Link,
        conflict: &Conflict,
    ) -> Result<Vec<ConflictWords>, String> {
        // Wording reads labels of a run that stops on this conflict: what it meets is not asked.
        let met = Met::default();
        let cx = self.cx(link, &met)?;
        Ok(self.words_of(cx, conflict))
    }

    fn words_of(&self, cx: Cx<'_>, conflict: &Conflict) -> Vec<ConflictWords> {
        let link = cx.link;
        let labels = &self.labels;
        let field_name = |field: usize| labels.fields[field].name.clone();
        match conflict {
            Conflict::Module(at, field) => {
                let (collected, _) = labels.path_candidates(self.module_path(link, *at));
                self.apart(*field, &collected[*field])
                    .map(|parts| {
                        (
                            "field",
                            self.module_name(link, *at).to_string(),
                            field_name(*field),
                            parts,
                        )
                    })
                    .into_iter()
                    .collect()
            }
            Conflict::Zones(at) => {
                let path = self.module_path(link, *at);
                let (_, leaves) = labels.path_candidates(path);
                let parts = leaves
                    .unwrap_or_default()
                    .iter()
                    .map(|name| name_part(name))
                    .collect();
                vec![("zones", path.to_string(), String::new(), parts)]
            }
            Conflict::Kind(symbol) => {
                let kinds = self.kind_sets.get(symbol).map_or(&[][..], Vec::as_slice);
                let parts = kinds
                    .iter()
                    .map(|&at| name_part(&self.kind_names[at]))
                    .collect();
                vec![("kind", symbol.clone(), String::new(), parts)]
            }
            Conflict::Symbol(symbol, field) => self
                .apart(*field, &self.symbol_candidates(cx, symbol, *field))
                .map(|parts| ("field", symbol.clone(), field_name(*field), parts))
                .into_iter()
                .collect(),
            Conflict::Provided(at) => {
                let path = self.module_path(link, *at);
                (0..labels.fields.len())
                    .filter(|&field| labels.columns[field])
                    .filter_map(|field| {
                        let candidates = labels.provided_candidates(field, *at, path);
                        self.apart(field, &candidates).map(|parts| {
                            (
                                "field",
                                self.module_name(link, *at).to_string(),
                                field_name(field),
                                parts,
                            )
                        })
                    })
                    .collect()
            }
        }
    }

    /// The pool of candidates that set a field apart, worded; None when they agree.
    fn apart(&self, field: usize, candidates: &[Sourced]) -> Option<Vec<Part>> {
        match self.labels.settle(field, candidates, "") {
            Settled::Apart(parts) => Some(parts),
            _ => None,
        }
    }

    /// The candidates symbol assignments that reach a symbol give one of its fields, as they
    /// stand: a symbol assignment fills no template.
    fn symbol_candidates(&self, cx: Cx<'_>, symbol: &str, field: usize) -> Vec<Sourced> {
        let link = cx.link;
        let path = cx
            .module_of_symbol(symbol)
            .map(|(_, at)| self.module_path(link, at));
        let mut out = Vec::new();
        for &place in &self.symbol_assigns {
            let assign = &self.labels.assigns[place];
            if !self.symbol_matches(link, assign, symbol, path) {
                continue;
            }
            for value in assign.sets_of(field) {
                let candidate = Candidate::of(value, None, self.labels.fields[field].kind);
                out.push((candidate, assign.overrides, Origin::Assign(place)));
            }
        }
        out
    }

    /// `explain` of a module's labels. `provided` holds, per field, what a
    /// Python provider gives the module's path now: `explain` reads providers whatever the plan
    /// read.
    pub fn explain_labels(
        &self,
        link: &Link,
        met: &Met,
        module: &str,
        provided: &[Option<ProviderValuePlan>],
    ) -> Result<Explained, String> {
        let link = self.own(link)?;
        let labels = &self.labels;
        if provided.len() != labels.fields.len() {
            return Err("explain needs a provider value per field".to_string());
        }
        // A name outside the graph reads as itself: a string of this call, over the rules' own.
        let mut strings = self.strings.clone();
        let sid = strings.intern(&link.core.it, module);
        let cx = Cx {
            strings: &strings,
            ..self.cx(link, met)?
        };
        let at = cx.module_at(sid);
        let namespace = if at.is_none() {
            labels.namespaces.get(module)
        } else {
            None
        };
        let label_path = at
            .map(|at| self.module_path(link, at))
            .or(namespace.map(|found| found.path.as_str()));
        let collected = label_path.map(|path| labels.path_candidates(path).0);
        let mut rows = Vec::new();
        for (field, spec) in labels.fields.iter().enumerate() {
            if spec.on_symbol {
                continue;
            }
            let labelled = match (at, namespace) {
                (Some(_), _) => {
                    let mut candidates = collected
                        .as_ref()
                        .map_or_else(Vec::new, |found| found[field].clone());
                    let given = provided[field].as_ref().filter(|_| spec.provided);
                    if let Some(found) = given {
                        candidates.push((
                            Candidate::of(&found.value, None, spec.kind),
                            false,
                            Origin::Given,
                        ));
                    }
                    let given = given.map_or("", |found| found.source.as_str());
                    match labels.settle(field, &candidates, given) {
                        Settled::Label(typed, source) => Some((typed, "label", source)),
                        _ => None,
                    }
                }
                (None, Some(found)) => match &found.labels[field] {
                    Some(Cell::Unknown) => Some((("unknown", Vec::new()), "apart", String::new())),
                    Some(label) => {
                        let candidates = collected.as_ref().map_or(&[][..], |found| &found[field]);
                        let source = match labels.settle(field, candidates, "") {
                            Settled::Label(_, source) => source,
                            _ => String::new(),
                        };
                        Some((labels.typed(label), "label", source))
                    }
                    None => None,
                },
                (None, None) => None,
            };
            let (typed, why, source) = labelled.unwrap_or_else(|| {
                if labels.failed[field] {
                    return (("unknown", Vec::new()), "failed", String::new());
                }
                match cx.domain_value_read(field, Some(sid), at, None).0 {
                    Value::Unknown => (("unknown", Vec::new()), "domain", String::new()),
                    _ => (("none", Vec::new()), "outside", String::new()),
                }
            });
            rows.push((spec.name.clone(), typed, why, source));
        }
        let handout_zones = (self.zone_field.is_some() && self.handed.contains_key(&sid))
            .then(|| typed_value(&cx.handout_zones(Some(sid))));
        let registry = at
            .and_then(|at| labels.registry_of[at as usize])
            .map(|found| {
                let registry = &labels.registries[found as usize];
                let lifecycle = if registry.lifecycle.is_empty() {
                    ("none", Vec::new())
                } else {
                    ("text", vec![registry.lifecycle.clone()])
                };
                (registry.name.clone(), lifecycle)
            });
        Ok(Explained {
            rows,
            handout_zones,
            registry,
        })
    }

    /// The ids of each entity's module, interned in `strings` (the call's own copy of the
    /// rules' strings), so a name outside the graph reads as itself.
    fn entity_modules(
        link: &Link,
        strings: &mut RuleStrings,
        entities: &[EntityName],
    ) -> Vec<Option<Sid>> {
        entities
            .iter()
            .map(|(module, _, _)| {
                module
                    .as_deref()
                    .map(|name| strings.intern(&link.core.it, name))
            })
            .collect()
    }

    /// An entity as the evaluator's entity rules read it: its module's place, and its symbol.
    fn entity_env<'a, 's>(
        cx: Cx<'a>,
        module: Option<Sid>,
        symbol: Option<&'s str>,
        subject: Option<&'s str>,
    ) -> EntityEnv<'a, 's> {
        let at = module.and_then(|module| cx.module_at(module));
        EntityEnv {
            cx,
            module,
            at,
            symbol: symbol.filter(|symbol| !symbol.is_empty()),
            subject,
        }
    }

    /// The truth of an entity selector (its plan tree as JSON) at each entity: it reads builtins,
    /// and declared fields with their domains.
    pub fn entity_truths(
        &self,
        link: &Link,
        met: &Met,
        selector: &str,
        entities: &[EntityName],
    ) -> Result<Vec<Truth>, String> {
        let link = self.own(link)?;
        let tree: NodePlan = serde_json::from_str(selector)
            .map_err(|error| format!("a selector that does not parse: {error}"))?;
        let node = Compiler {
            fields: &self.field_names,
            it: self.strings.with(&link.core.it),
            reading: Reading::Entity,
        }
        .node(&tree)?;
        check_columns(
            &self.labels,
            "an entity selector given at run time",
            &refs_of(&node),
        )?;
        let mut strings = self.strings.clone();
        let modules = Self::entity_modules(link, &mut strings, entities);
        let cx = Cx {
            strings: &strings,
            ..self.cx(link, met)?
        };
        Ok(entities
            .iter()
            .zip(modules)
            .map(|((_, symbol, subject), module)| {
                let env = Self::entity_env(cx, module, symbol.as_deref(), subject.as_deref());
                evaluate(&node, &env)
            })
            .collect())
    }

    /// Each entity's values at `paths` (entity refs), rendered as identity columns
    /// (`rules.base.project`).
    pub fn entity_identities(
        &self,
        link: &Link,
        met: &Met,
        paths: &[Vec<String>],
        entities: &[EntityName],
    ) -> Result<Vec<Vec<String>>, String> {
        let link = self.own(link)?;
        let compiler = Compiler {
            fields: &self.field_names,
            it: self.strings.with(&link.core.it),
            reading: Reading::Entity,
        };
        let fields: Vec<_> = paths.iter().map(|path| compiler.reference(path)).collect();
        check_columns(&self.labels, "an identity given at run time", &fields)?;
        let mut strings = self.strings.clone();
        let modules = Self::entity_modules(link, &mut strings, entities);
        let cx = Cx {
            strings: &strings,
            ..self.cx(link, met)?
        };
        Ok(entities
            .iter()
            .zip(modules)
            .map(|((_, symbol, subject), module)| {
                let env = Self::entity_env(cx, module, symbol.as_deref(), subject.as_deref());
                fields
                    .iter()
                    .map(|field| render(&env.resolve(*field)))
                    .collect()
            })
            .collect())
    }

    /// A module field's value at each named module, for a module the
    /// value column does not hold: a directory without `__init__.py`, or a name outside the graph.
    pub fn module_field_values(
        &self,
        link: &Link,
        met: &Met,
        field: &str,
        modules: &[String],
    ) -> Result<Vec<Typed>, String> {
        let link = self.own(link)?;
        let field = self
            .labels
            .fields
            .iter()
            .position(|spec| spec.name == field && !spec.on_symbol)
            .ok_or_else(|| format!("no module field {field}"))?;
        let mut strings = self.strings.clone();
        let sids: Vec<Sid> = modules
            .iter()
            .map(|name| strings.intern(&link.core.it, name))
            .collect();
        let cx = Cx {
            strings: &strings,
            ..self.cx(link, met)?
        };
        Ok(sids
            .into_iter()
            .map(|sid| typed_value(&cx.field_value(field, Some(sid), cx.module_at(sid), None)))
            .collect())
    }

    /// The directories without `__init__.py` that hold graph modules: (dotted name, directory),
    /// sorted by name.
    pub fn namespace_directories(&self) -> Vec<(String, String)> {
        let mut out: Vec<(String, String)> = self
            .labels
            .namespaces
            .iter()
            .map(|(name, found)| (name.to_string(), found.directory.clone()))
            .collect();
        out.sort();
        out
    }
}
