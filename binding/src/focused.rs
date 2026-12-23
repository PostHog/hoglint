//! What a focused check (hoglint/focused) asks of a link beside the change core's calls: the
//! modules its judgment reads, found before their views are installed; the hand-outs and the
//! symbol page its index keeps.

use crate::link::Link;
use hoglint_facts::link::Link as CoreLink;
use hoglint_facts::link::intern::Sid;
use hoglint_facts::link::rules::Rules as CoreRules;
use hoglint_facts::link::rules::focus::{HandOuts, LinkHandOuts};
use hoglint_facts::link::rules::plan::KindPlan;
use hoglint_facts::link::rules::symbols::page;
use pyo3::prelude::*;
use rustc_hash::FxHashSet;
use std::cell::RefCell;

/// (module, its kept hand-outs) per module: None for one that hands out nothing.
type Records = Vec<(String, Option<Vec<(String, String)>>)>;

/// The hand-outs of the modules the link installed, and the index's of every other module, read
/// through `store` (hoglint/focused/link.py `HandOutStore`): `handed(module)` gives the names a
/// module's handed imports target, `offering(origins)` the modules that hand out an origin.
struct Stored<'a, 'py> {
    link: &'a CoreLink,
    live: LinkHandOuts<'a>,
    installed: &'a FxHashSet<Sid>,
    store: &'a Bound<'py, PyAny>,
    error: RefCell<Option<PyErr>>,
}

impl Stored<'_, '_> {
    fn fail(&self, error: PyErr) {
        self.error.borrow_mut().get_or_insert(error);
    }
}

impl HandOuts for Stored<'_, '_> {
    fn handed(&self, module: Sid) -> Vec<String> {
        if self.installed.contains(&module) {
            return self.live.handed(module);
        }
        let name = self.link.core.it.s(module);
        match self
            .store
            .call_method1("handed", (name,))
            .and_then(|found| found.extract::<Vec<String>>())
        {
            Ok(names) => names,
            Err(error) => {
                self.fail(error);
                Vec::new()
            }
        }
    }

    fn offering(&self, origins: &FxHashSet<Sid>, skip: &FxHashSet<Sid>) -> Vec<Sid> {
        // The link holds the hand-outs of the installed modules alone; the store answers for
        // the others, and its rows of an installed module may be older than the link's.
        let mut out = self.live.offering(origins, skip);
        let it = &self.link.core.it;
        let mut names: Vec<&str> = origins.iter().map(|&origin| it.s(origin)).collect();
        names.sort_unstable();
        let found = match self
            .store
            .call_method1("offering", (names,))
            .and_then(|found| found.extract::<Vec<String>>())
        {
            Ok(found) => found,
            Err(error) => {
                self.fail(error);
                return out;
            }
        };
        for name in found {
            let Some(module) = it.get(&name) else {
                continue;
            };
            if self.installed.contains(&module) || skip.contains(&module) || out.contains(&module) {
                continue;
            }
            out.push(module);
        }
        out
    }
}

#[pymethods]
impl Link {
    /// The edge indexes, built before the freeze (`Link::build_unfrozen_index`): a focused check
    /// reads the edges of the views it installed so far.
    fn build_unfrozen_index(&mut self) -> PyResult<()> {
        self.writable("building the edge index")?;
        self.inner.build_unfrozen_index();
        Ok(())
    }

    /// The modules a focused judgment of the edges of `sources` labels (`Rules.focus_modules`),
    /// over the views installed so far, with every other module's hand-outs read from `store`;
    /// and the paths of their files, which the next `install_views` installs. The edge index must
    /// be built.
    fn focus_files(
        &self,
        sources: Vec<String>,
        store: &Bound<'_, PyAny>,
    ) -> PyResult<(Vec<String>, Vec<String>)> {
        let link = &self.inner;
        let it = &link.core.it;
        let ids: Vec<Sid> = sources.iter().filter_map(|name| it.get(name)).collect();
        let modules = match &self.installed {
            None => CoreRules::focus_modules_with(link, &ids, &LinkHandOuts::new(link)),
            Some(installed) => {
                let hand_outs = Stored {
                    link,
                    live: LinkHandOuts::new(link),
                    installed,
                    store,
                    error: RefCell::new(None),
                };
                let found = CoreRules::focus_modules_with(link, &ids, &hand_outs);
                if let Some(error) = hand_outs.error.into_inner() {
                    return Err(error);
                }
                found
            }
        };
        let wanted: FxHashSet<Sid> = modules.iter().copied().collect();
        let files = link
            .scopes
            .iter()
            .filter(|scope| wanted.contains(&scope.module))
            .map(|scope| link.core.facts.files[scope.file as usize].path.to_string())
            .collect();
        let names = modules
            .into_iter()
            .map(|module| it.s(module).to_string())
            .collect();
        Ok((names, files))
    }

    /// Each of `modules` (every module with hand-outs: None) with its hand-outs as the focused
    /// index keeps them: (target module, target name) of each handed module-scope import
    /// (`LinkHandOuts::records`), None for a module that hands out nothing. The edge index must
    /// be built.
    #[pyo3(signature = (modules=None))]
    fn hand_out_records(&self, modules: Option<Vec<String>>) -> Records {
        let link = &self.inner;
        let it = &link.core.it;
        let records = LinkHandOuts::new(link);
        if let Some(modules) = modules {
            return modules
                .into_iter()
                .map(|name| {
                    let found = it.get(&name).and_then(|module| records.records(module));
                    (name, found)
                })
                .collect();
        }
        let mut out: Records = link
            .hand_outs
            .keys()
            .map(|&module| (it.s(module).to_string(), records.records(module)))
            .collect();
        out.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        out
    }

    /// Opens the focused index's symbol page over the rows of the selection's `modules`
    /// (`symbols::page::open`) and keeps it for `Rules.focused`. `kinds` is the plan's kinds as
    /// JSON. Gives why the page cannot serve this check exactly, None when it can.
    fn focus_symbols(
        &mut self,
        page: &[u8],
        owners: &[u8],
        links: &[u8],
        modules: Vec<String>,
        kinds: &str,
    ) -> PyResult<Option<String>> {
        let kinds: Vec<KindPlan> = serde_json::from_str(kinds).map_err(crate::invalid)?;
        self.focus_symbols = None;
        match page::open(&self.inner, page.to_vec(), owners, links, &modules, &kinds) {
            Ok(found) => {
                self.focus_symbols = Some(found);
                Ok(None)
            }
            Err(why) => Ok(Some(why)),
        }
    }
}
