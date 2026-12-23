//! The rules' own strings, over the link's string table, which the rules only read.
//!
//! A string the link holds keeps its id. A string the link lacks gets the next id after the
//! link's last, in the order the rules first meet it: the ids the rules wrote into the link's
//! table before (D253), so no id moves. The link is frozen while the rules read it, and
//! `Rules::cx` reads only the link the rules were made over, and only while its table has not
//! grown (`over_whole`): a grown table could give a link string one of the rules' own ids.

use super::super::intern::{Interner, Sid, hash_of};
use rustc_hash::FxHashMap;

/// The strings the rules hold that the link's table lacks.
#[derive(Clone, Default)]
pub struct RuleStrings {
    /// The length of the link's table when the rules were made: the first id the rules own.
    base: u32,
    texts: Vec<Box<str>>,
    /// The ids of `texts` by the hash the link's table uses, so a lookup hashes a text once.
    ids: FxHashMap<u64, Vec<Sid>>,
}

impl RuleStrings {
    pub fn over(link: &Interner) -> RuleStrings {
        RuleStrings {
            base: u32::try_from(link.len()).expect("a string table fits u32 ids"),
            ..RuleStrings::default()
        }
    }

    /// Whether `link` is the whole table these strings were made over: it has not grown, so no
    /// id of the link's can equal one of the rules' own.
    pub fn over_whole(&self, link: &Interner) -> bool {
        link.len() == self.base as usize
    }

    /// The id of `text`: the link's, or one of the rules' own, made when new.
    pub fn intern(&mut self, link: &Interner, text: &str) -> Sid {
        let hash = hash_of(text);
        if let Some(id) = self.find(link, hash, text) {
            return id;
        }
        let id = self.base + u32::try_from(self.texts.len()).expect("rule strings fit u32 ids");
        self.texts.push(text.into());
        self.ids.entry(hash).or_default().push(id);
        id
    }

    pub fn get(&self, link: &Interner, text: &str) -> Option<Sid> {
        self.find(link, hash_of(text), text)
    }

    fn find(&self, link: &Interner, hash: u64, text: &str) -> Option<Sid> {
        link.find(hash, text).or_else(|| {
            let ids = self.ids.get(&hash)?;
            ids.iter()
                .copied()
                .find(|&id| &*self.texts[(id - self.base) as usize] == text)
        })
    }

    pub fn s<'a>(&'a self, link: &'a Interner, id: Sid) -> &'a str {
        if id < self.base {
            return link.s(id);
        }
        &self.texts[(id - self.base) as usize]
    }

    /// The link's strings and these, as one table to read.
    pub fn with<'a>(&'a self, link: &'a Interner) -> Strings<'a> {
        Strings { link, own: self }
    }
}

/// The link's strings and the rules' own, read as one table.
#[derive(Clone, Copy)]
pub struct Strings<'a> {
    link: &'a Interner,
    own: &'a RuleStrings,
}

impl<'a> Strings<'a> {
    pub fn get(&self, text: &str) -> Option<Sid> {
        self.own.get(self.link, text)
    }

    pub fn s(&self, id: Sid) -> &'a str {
        self.own.s(self.link, id)
    }
}

#[cfg(test)]
mod tests {
    use super::RuleStrings;
    use crate::link::intern::Interner;

    #[test]
    fn a_rule_string_gets_the_id_the_link_would_have_given_it() {
        let mut link = Interner::new();
        let module = link.intern("core.a");
        let mut rules = RuleStrings::over(&link);
        let directory = rules.intern(&link, "products");
        let unknown = rules.intern(&link, "unknown");
        assert_eq!(rules.intern(&link, "core.a"), module);
        assert_eq!(rules.intern(&link, "products"), directory);
        // The ids the rules wrote into the link's table before.
        assert_eq!(link.intern("products"), directory);
        assert_eq!(link.intern("unknown"), unknown);
        let rules = {
            let mut rules = RuleStrings::over(&Interner::new());
            rules.intern(&Interner::new(), "x");
            rules
        };
        assert_eq!(rules.s(&Interner::new(), 1), "x");
    }
}
