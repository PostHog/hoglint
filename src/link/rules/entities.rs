//! Rules over entities (hoglint/rules/entities.py): a layout rule's `select` and `require` on
//! every module or symbol, an inventory's `exactly_one`, the roots a layout rule's `within`
//! names, what a layout rule's required files define, and the modules a registry's glob holds.

use super::conflicts::Met;
use super::env::{Cx, EntityEnv};
use super::glob::{Glob, fill};
use super::labels::Typed;
use super::plan::EntitiesRulePlan;
use super::selector::{Compiler, Node, Ref, Resolve, evaluate};
use super::staged::class_truth;
use super::symbols::SymbolFacts;
use super::value::{Truth, Value, render};
use super::{RuleKind, Rules};
use crate::link::Link;
use crate::link::intern::Sid;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// A rule over entities: a layout rule or an entity inventory.
pub struct EntityRule {
    /// Its `select`, in its `and` parts, and `require`: entity selectors.
    selection: Vec<Node>,
    require: Option<Node>,
    on_symbol: bool,
    /// The kinds a `select` pins, so on symbols only their members and the symbols of unknown
    /// kind are read.
    wanted: Option<Vec<String>>,
    /// An inventory's `exactly_one` field.
    exactly_one: Option<Ref>,
    identity: Vec<Ref>,
}

impl EntityRule {
    pub fn new(plan: &EntitiesRulePlan, entity: &Compiler) -> Result<EntityRule, String> {
        let entities = &plan.entities;
        Ok(EntityRule {
            selection: entity.nodes(&plan.selection)?,
            require: plan
                .require
                .as_ref()
                .map(|node| entity.node(node))
                .transpose()?,
            on_symbol: entities.on_symbol,
            wanted: entities.wanted.clone(),
            exactly_one: entities
                .exactly_one
                .as_ref()
                .map(|name| entity.reference(std::slice::from_ref(name))),
            identity: plan
                .identity
                .iter()
                .map(|path| entity.reference(path))
                .collect(),
        })
    }

    pub fn nodes(&self) -> Vec<&Node> {
        self.selection.iter().chain(&self.require).collect()
    }

    pub fn refs(&self, out: &mut Vec<Ref>) {
        out.extend(&self.identity);
        out.extend(self.exactly_one);
    }
}

/// (module, its place, symbol, subject) of one entity a rule looks at.
type Entity = (Option<Sid>, Option<u32>, Option<String>, String);

/// What a rule over entities reports, in order, as data the rule's Python class words
/// (`EntityRule.report_rows`): (what, subject, module, count, identity). What: "finding",
/// "unknown-selection" (whether the entity is selected), or "unknown-value" (an inventory's
/// field); the count of an inventory's values, else 0; the identity of a finding, else empty.
pub type EntityRow = (&'static str, String, Option<String>, u32, Vec<String>);

use std::hash::Hash;
#[derive(Default)]
pub struct EntityDelta {
    pub rows: Vec<EntityRow>,
    pub judged: usize,
    pub reused: usize,
    pub data: Vec<u8>,
}
#[derive(serde::Serialize, serde::Deserialize)]
enum Reported {
    Finding,
    Selection,
    Value,
}
impl Reported {
    fn name(&self) -> &'static str {
        match self {
            Self::Finding => "finding",
            Self::Selection => "unknown-selection",
            Self::Value => "unknown-value",
        }
    }
}
type EntityAnswer = (Reported, u32, Vec<String>);
#[derive(serde::Serialize, serde::Deserialize)]
struct SavedEntity {
    key: [u8; 32],
    answer: Option<EntityAnswer>,
}

impl Rules {
    /// (module, its place, symbol, subject) of every entity the rule looks at: the graph's
    /// modules or the symbols, sorted by name.
    fn entities(&self, cx: Cx<'_>, rule: &EntityRule) -> Vec<Entity> {
        let link = cx.link;
        let it = &link.core.it;
        if !rule.on_symbol {
            let mut modules: Vec<(&str, Sid, u32)> = self
                .modules
                .iter()
                .enumerate()
                .map(|(at, module)| (it.s(*module), *module, at as u32))
                .collect();
            modules.sort_unstable();
            return modules
                .into_iter()
                .map(|(name, module, at)| (Some(module), Some(at), None, name.to_string()))
                .collect();
        }
        let mut symbols: Vec<String> = match &rule.wanted {
            None => SymbolFacts::all_symbols(link)
                .into_iter()
                .map(|sid| it.s(sid).to_string())
                .collect(),
            Some(wanted) => self.kind_candidates(link, wanted),
        };
        symbols.sort();
        symbols.dedup();
        symbols
            .into_iter()
            .map(|symbol| {
                let owner = cx.module_of_symbol(&symbol);
                (
                    owner.map(|(module, _)| module),
                    owner.map(|(_, at)| at),
                    Some(symbol.clone()),
                    symbol,
                )
            })
            .collect()
    }

    /// The symbols with facts whose kind is not known to be outside `wanted`.
    fn kind_candidates(&self, link: &Link, wanted: &[String]) -> Vec<String> {
        let wanted: Vec<usize> = self
            .kind_names
            .iter()
            .enumerate()
            .filter(|(_, name)| wanted.contains(name))
            .map(|(at, _)| at)
            .collect();
        let sets = &self.kind_sets;
        let mut out = sets.members(None);
        out.extend(sets.conflicts());
        for index in wanted {
            out.extend(sets.members(Some(index)));
        }
        out.retain(|name| SymbolFacts::has(link, name));
        out
    }

    /// What layout rule or entity inventory `index` reports on its entities.
    pub fn entity_rows(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
    ) -> Result<Vec<EntityRow>, String> {
        Ok(self.entity_delta(link, met, index, None)?.rows)
    }

    pub fn entity_delta(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        previous: Option<&[u8]>,
    ) -> Result<EntityDelta, String> {
        let (_, rule) = self.rule_as(index, "entities", |kind| match kind {
            RuleKind::Entities(found) => Some(found),
            _ => None,
        })?;
        let cx = self.cx(link, met)?;
        let active = previous.is_some() && !self.touch;
        let refs = self.rules[index].refs();
        let mut old: FxHashMap<String, SavedEntity> = previous
            .and_then(super::delta::pages::unpack)
            .unwrap_or_default();
        let mut next = std::collections::BTreeMap::new();
        let mut result = EntityDelta::default();
        for (module, at, symbol, subject) in self.entities(cx, rule) {
            let env = EntityEnv::of(cx, module.zip(at), symbol.as_deref(), Some(&subject));
            let module_name = module.map(|m| cx.text(m).to_owned());
            let mut stamp = super::inputs::Stamp::default();
            if active {
                module_name.hash(&mut stamp);
                for field in &refs {
                    env.resolve(*field).hash(&mut stamp);
                }
            }
            let key: [u8; 32] = if active { stamp.key() } else { [0; 32] };
            let answer =
                if let Some(saved) = old.remove(&subject).filter(|s| active && s.key == key) {
                    result.reused += 1;
                    saved.answer
                } else {
                    result.judged += 1;
                    self.entity_answer(rule, &env)
                };
            if let Some((kind, count, identity)) = &answer {
                result.rows.push((
                    kind.name(),
                    subject.clone(),
                    module_name,
                    *count,
                    identity.clone(),
                ));
            }
            if active {
                next.insert(subject, SavedEntity { key, answer });
            }
        }
        if active && (result.judged != 0 || !old.is_empty()) {
            result.data = super::delta::pages::pack(&next)?;
        }
        Ok(result)
    }

    fn entity_answer(
        &self,
        entities: &EntityRule,
        env: &EntityEnv<'_, '_>,
    ) -> Option<EntityAnswer> {
        let selected = class_truth(&entities.selection, env, self.touch);
        if selected == Truth::Unknown {
            return Some((Reported::Selection, 0, Vec::new()));
        }
        if selected != Truth::True {
            return None;
        }
        let count = if let Some(field) = entities.exactly_one {
            let count = match env.resolve(field) {
                Value::Unknown => return Some((Reported::Value, 0, Vec::new())),
                Value::Set(items) => items.len() as u32,
                _ => 0,
            };
            if count == 1 {
                return None;
            }
            count
        } else {
            if entities
                .require
                .as_ref()
                .is_some_and(|node| evaluate(node, env) == Truth::True)
            {
                return None;
            }
            0
        };
        let identity = entities
            .identity
            .iter()
            .map(|field| render(&env.resolve(*field)))
            .collect();
        Some((Reported::Finding, count, identity))
    }

    /// `LevelEvaluator.groups`: the distinct known values of level `index`'s group field on the
    /// graph modules where the level's `select` is true, in the order first read. Python names
    /// each group by its value's text.
    pub fn level_groups(&self, link: &Link, met: &Met, index: usize) -> Result<Vec<Typed>, String> {
        let mut out = Vec::new();
        let mut seen = FxHashSet::default();
        self.visit_groups(
            link,
            met,
            index,
            self.modules.iter().enumerate().map(|(i, &m)| (m, i as u32)),
            |_, group| {
                if seen.insert(group.clone()) {
                    out.push(group);
                }
            },
        )?;
        Ok(out)
    }

    fn visit_groups(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        places: impl Iterator<Item = (Sid, u32)>,
        mut emit: impl FnMut(Sid, Typed),
    ) -> Result<(), String> {
        let level = self
            .levels
            .get(index)
            .ok_or_else(|| format!("no level {index} in the plan"))?;
        let (field, select) = (level.field, level.select.as_ref());
        let cx = self.cx(link, met)?;

        for (module, at) in places {
            let env = EntityEnv::of(cx, Some((module, at)), None, None);
            let group = match env.resolve(field) {
                Value::Text(text) => ("text", vec![text.into_owned()]),
                Value::Zone(zone) => ("zone", vec![zone.name.clone()]),
                Value::Bool(flag) => (
                    "bool",
                    vec![if flag { "True" } else { "False" }.to_string()],
                ),
                Value::Set(items) => ("set", items.iter().map(ToString::to_string).collect()),
                Value::Unknown | Value::None => continue,
                other => return Err(format!("a level groups by a field read as {other:?}")),
            };
            if let Some(node) = select
                && evaluate(node, &env) != Truth::True
            {
                continue;
            }
            emit(module, group);
        }
        Ok(())
    }

    /// The roots `within` names among the graph's module paths, sorted.
    pub fn layout_roots(&self, link: &Link, within: &str) -> Result<Vec<String>, String> {
        let link = self.own(link)?;
        let glob = Glob::new(&format!("{within}/**"))?;
        let mut out: Vec<String> = (0..self.modules.len() as u32)
            .filter_map(|at| {
                glob.captures(self.module_path(link, at))
                    .map(|captures| fill(within, &captures))
            })
            .collect();
        out.sort();
        out.dedup();
        Ok(out)
    }

    /// The declarations (`function`, `class`) of the symbols the core declares in the module of
    /// each path, sorted; None for a path that no graph module has. A layout rule's required file
    /// that names a declaration reads it (`LayoutPrimitive.check_files`).
    pub fn defined_in(
        &self,
        link: &Link,
        paths: &[String],
    ) -> Result<Vec<Option<Vec<String>>>, String> {
        let link = self.own(link)?;
        let modules: FxHashSet<_> = (0..self.modules.len() as u32)
            .map(|at| self.module_path(link, at))
            .collect();
        let wanted: FxHashSet<_> = paths.iter().map(String::as_str).collect();
        let mut found: FxHashMap<&str, BTreeSet<&str>> = FxHashMap::default();
        for (&file, places) in &link.symbols.by_file {
            let path = link.core.facts.files[file as usize].path.as_ref();
            if !wanted.contains(path) {
                continue;
            }
            let kinds = found.entry(path).or_default();
            for &at in places {
                kinds.insert(if link.symbols.order[at].1 == 2 {
                    "class"
                } else {
                    "function"
                });
                if kinds.len() == 2 {
                    break;
                }
            }
        }
        Ok(paths
            .iter()
            .map(|p| {
                let path = p.as_str();
                modules.contains(path).then(|| {
                    found
                        .get(path)
                        .into_iter()
                        .flatten()
                        .map(ToString::to_string)
                        .collect()
                })
            })
            .collect())
    }

    /// The graph's (module, path) whose path a registry's `module` glob matches, by module name
    /// (`LayoutPrimitive.check_registry`).
    pub fn registry_modules(
        &self,
        link: &Link,
        pattern: &str,
    ) -> Result<Vec<(String, String)>, String> {
        let link = self.own(link)?;
        let glob = Glob::new(pattern)?;
        let it = &link.core.it;
        let mut out: Vec<(String, String)> = (0..self.modules.len() as u32)
            .filter(|at| glob.is_match(self.module_path(link, *at)))
            .map(|at| {
                (
                    it.s(self.modules[at as usize]).to_string(),
                    self.module_path(link, at).to_string(),
                )
            })
            .collect();
        out.sort();
        Ok(out)
    }
}
