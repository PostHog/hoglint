//! Three-valued truth and selector values (hoglint/selectors.py): the comparisons a selector
//! makes, and how a value renders as an identity column.

use crate::link::scope::CONTEXT_NAMES;
use std::borrow::Cow;

#[derive(Clone, Copy, PartialEq, Eq, Debug, serde::Serialize, serde::Deserialize)]
pub enum Truth {
    False,
    True,
    Unknown,
}

impl Truth {
    pub fn of(value: bool) -> Truth {
        if value { Truth::True } else { Truth::False }
    }

    #[must_use]
    pub fn negate(self) -> Truth {
        match self {
            Truth::False => Truth::True,
            Truth::True => Truth::False,
            Truth::Unknown => Truth::Unknown,
        }
    }

    /// The truth's name, its value in `selectors.Truth`.
    pub fn name(self) -> &'static str {
        match self {
            Truth::False => "false",
            Truth::True => "true",
            Truth::Unknown => "unknown",
        }
    }
}

/// Kleene `and`: false wins, then unknown.
pub fn all_of(parts: impl IntoIterator<Item = Truth>) -> Truth {
    let mut out = Truth::True;
    for part in parts {
        match part {
            Truth::False => return Truth::False,
            Truth::Unknown => out = Truth::Unknown,
            Truth::True => {}
        }
    }
    out
}

/// Kleene `or`: true wins, then unknown.
pub fn any_of(parts: impl IntoIterator<Item = Truth>) -> Truth {
    let mut out = Truth::False;
    for part in parts {
        match part {
            Truth::True => return Truth::True,
            Truth::Unknown => out = Truth::Unknown,
            Truth::False => {}
        }
    }
    out
}

/// A zone and its ancestors, nearest first.
#[derive(Hash, Debug)]
pub struct Zone {
    pub name: String,
    pub chain: Vec<String>,
}

/// One resolved operand (`selectors.Value`).
#[derive(Clone, Hash, Debug)]
pub enum Value<'a> {
    Unknown,
    None,
    Text(Cow<'a, str>),
    Bool(bool),
    /// A frozenset of strings.
    Set(Vec<&'a str>),
    /// An edge's contexts: a frozenset of context names, as bits.
    Contexts(u8),
    /// A zone: its name, compared by ancestry against a plain value.
    Zone(&'a Zone),
    /// A list literal: a tuple of strings.
    List(&'a [String]),
}

fn context_names(bits: u8) -> Vec<&'static str> {
    CONTEXT_NAMES
        .iter()
        .enumerate()
        .filter(|(bit, _)| bits & (1 << bit) != 0)
        .map(|(_, name)| *name)
        .collect()
}

impl<'a> Value<'a> {
    pub fn text(text: &'a str) -> Value<'a> {
        Value::Text(Cow::Borrowed(text))
    }

    /// A known string, or `none` when it is empty: how edge fields and endpoint names read.
    pub fn text_or_none(text: &'a str) -> Value<'a> {
        if text.is_empty() {
            Value::None
        } else {
            Value::text(text)
        }
    }

    pub fn is_unknown(&self) -> bool {
        matches!(self, Value::Unknown)
    }

    fn is_none(&self) -> bool {
        matches!(self, Value::None)
    }

    /// `isinstance(data, frozenset)`.
    fn is_frozenset(&self) -> bool {
        matches!(self, Value::Set(_) | Value::Contexts(_))
    }

    fn chain(&self) -> Option<&[String]> {
        match self {
            Value::Zone(zone) => Some(&zone.chain),
            _ => None,
        }
    }

    /// `selectors.scalar`: a value read as text, in its one text form (D45): a bool as
    /// true/false, a set or a list as its identity column.
    fn scalar(&self) -> Cow<'_, str> {
        match self {
            Value::Text(text) => Cow::Borrowed(text),
            Value::Zone(zone) => Cow::Borrowed(&zone.name),
            Value::Unknown | Value::None => Cow::Borrowed("None"),
            other => Cow::Owned(render(other)),
        }
    }

    /// `selectors.members`: a set's items, a zone and its ancestors, else the value itself.
    pub fn members(&self) -> Vec<Cow<'_, str>> {
        match self {
            Value::Zone(zone) => zone
                .chain
                .iter()
                .map(|item| Cow::Borrowed(item.as_str()))
                .collect(),
            Value::Set(items) => items.iter().map(|item| Cow::Borrowed(*item)).collect(),
            Value::List(items) => items
                .iter()
                .map(|item| Cow::Borrowed(item.as_str()))
                .collect(),
            Value::Contexts(bits) => context_names(*bits)
                .into_iter()
                .map(Cow::Borrowed)
                .collect(),
            other => vec![other.scalar()],
        }
    }

    /// Visit the same members as `members`, stopping at the first match.
    fn any_member(&self, mut test: impl FnMut(&str) -> bool) -> bool {
        match self {
            Value::Zone(zone) => zone.chain.iter().any(|name| test(name)),
            Value::Set(items) => items.iter().copied().any(test),
            Value::List(items) => items.iter().any(|item| test(item)),
            Value::Contexts(bits) => CONTEXT_NAMES
                .iter()
                .enumerate()
                .any(|(bit, name)| bits & (1 << bit) != 0 && test(name)),
            Value::Bool(value) => test(if *value { "true" } else { "false" }),
            other => test(&other.scalar()),
        }
    }

    /// `selectors.set_members`: `subset_of` reads a plain string as a comma-separated set.
    fn set_members(&self) -> Vec<Cow<'_, str>> {
        match self {
            Value::None => Vec::new(),
            Value::Text(text) => split_list(text).into_iter().map(Cow::Borrowed).collect(),
            other => other.members(),
        }
    }
}

/// A comma-separated list, as producer attrs and symbol facts carry sets.
pub fn split_list(raw: &str) -> Vec<&str> {
    raw.split(',')
        .map(str::trim)
        .filter(|item| !item.is_empty())
        .collect()
}

fn same_items(left: &[Cow<'_, str>], right: &[Cow<'_, str>]) -> bool {
    left.iter().all(|item| right.contains(item)) && right.iter().all(|item| left.contains(item))
}

pub fn equals(left: &Value, right: &Value) -> Truth {
    if left.is_unknown() || right.is_unknown() {
        return Truth::Unknown;
    }
    if left.is_none() || right.is_none() {
        return Truth::of(left.is_none() && right.is_none());
    }
    let collection = |value: &Value| value.is_frozenset() || matches!(value, Value::List(_));
    if collection(left) && collection(right) {
        return Truth::of(same_items(&left.members(), &right.members()));
    }
    match (left.chain(), right.chain()) {
        (Some(chain), None) => return Truth::of(chain.iter().any(|item| *item == right.scalar())),
        (None, Some(chain)) => return Truth::of(chain.iter().any(|item| *item == left.scalar())),
        _ => {}
    }
    if left.is_frozenset() {
        return Truth::of(left.members().contains(&right.scalar()));
    }
    if right.is_frozenset() {
        return Truth::of(right.members().contains(&left.scalar()));
    }
    Truth::of(left.scalar() == right.scalar())
}

pub fn contained(left: &Value, right: &Value) -> Truth {
    if left.is_unknown() || right.is_unknown() {
        return Truth::Unknown;
    }
    if left.is_none() || right.is_none() {
        return Truth::False;
    }
    Truth::of(left.any_member(|item| right.any_member(|other| other == item)))
}

pub fn subset(left: &Value, right: &Value) -> Truth {
    if left.is_unknown() || right.is_unknown() {
        return Truth::Unknown;
    }
    let right = right.set_members();
    Truth::of(left.set_members().iter().all(|item| right.contains(item)))
}

pub fn starts(left: &Value, right: &Value) -> Truth {
    if left.is_unknown() || right.is_unknown() {
        return Truth::Unknown;
    }
    if left.is_none() || right.is_none() {
        return Truth::False;
    }
    Truth::of(left.scalar().starts_with(right.scalar().as_ref()))
}

pub fn truthy(value: &Value) -> Truth {
    match value {
        Value::Unknown => Truth::Unknown,
        Value::None => Truth::False,
        Value::Text(text) => Truth::of(!text.is_empty()),
        Value::Bool(flag) => Truth::of(*flag),
        Value::Set(items) => Truth::of(!items.is_empty()),
        Value::List(items) => Truth::of(!items.is_empty()),
        Value::Contexts(_) => Truth::True,
        Value::Zone(zone) => Truth::of(!zone.name.is_empty()),
    }
}

/// `selectors.render_value`: one identity column, `?` unknown and `-` none.
pub fn render(value: &Value) -> String {
    let joined = |mut items: Vec<Cow<'_, str>>| {
        items.sort();
        items.dedup();
        if items.is_empty() {
            "-".to_string()
        } else {
            items.join(",")
        }
    };
    match value {
        Value::Unknown => "?".to_string(),
        Value::None => "-".to_string(),
        Value::Bool(flag) => if *flag { "true" } else { "false" }.to_string(),
        Value::Set(_) | Value::Contexts(_) => joined(value.members()),
        Value::List(items) => {
            let mut items: Vec<Cow<'_, str>> = items
                .iter()
                .map(|item| Cow::Borrowed(item.as_str()))
                .collect();
            items.sort();
            if items.is_empty() {
                "-".to_string()
            } else {
                items.join(",")
            }
        }
        Value::Text(text) => text.to_string(),
        Value::Zone(zone) => zone.name.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(value: &str) -> Value<'_> {
        Value::text(value)
    }

    #[test]
    fn containment_matches_the_materialized_members() {
        let zone = Zone {
            name: "api".into(),
            chain: vec!["api".into(), "backend".into()],
        };
        let names = ["backend".into(), "test".into(), "true".into()];
        let values = [
            text(""),
            text("false"),
            text("test"),
            text("Test"),
            Value::Bool(true),
            Value::Bool(false),
            Value::Set(vec![]),
            Value::Set(vec!["api", "false"]),
            Value::List(&names),
            Value::Zone(&zone),
            Value::Contexts(0),
            Value::Contexts(3),
            Value::Contexts(u8::MAX),
        ];
        for left in &values {
            for right in &values {
                let members = right.members();
                let expected = left.members().iter().any(|item| members.contains(item));
                assert_eq!(
                    contained(left, right),
                    Truth::of(expected),
                    "{left:?} in {right:?}"
                );
            }
        }
        assert_eq!(contained(&Value::None, &Value::Unknown), Truth::Unknown);
        assert_eq!(contained(&Value::None, &text("None")), Truth::False);
    }

    #[test]
    fn a_zone_matches_a_plain_value_by_ancestry_and_another_zone_by_name() {
        let api = Zone {
            name: "api".into(),
            chain: vec!["api".into(), "backend".into()],
        };
        let backend = Zone {
            name: "backend".into(),
            chain: vec!["backend".into()],
        };
        assert_eq!(equals(&Value::Zone(&api), &text("backend")), Truth::True);
        assert_eq!(
            equals(&Value::Zone(&api), &Value::Zone(&backend)),
            Truth::False
        );
        let list = ["backend".to_string()];
        assert_eq!(
            contained(&Value::Zone(&api), &Value::List(&list)),
            Truth::True
        );
    }

    #[test]
    fn a_set_matches_a_member_and_a_list_literal_its_items() {
        assert_eq!(equals(&Value::Set(vec!["a", "b"]), &text("a")), Truth::True);
        let list = ["a".to_string()];
        assert_eq!(equals(&Value::List(&list), &text("a")), Truth::True);
        assert_eq!(equals(&Value::List(&list), &text("('a',)")), Truth::False);
        assert_eq!(
            equals(&Value::List(&list), &Value::Set(vec!["a"])),
            Truth::True
        );
    }

    #[test]
    fn a_set_as_text_is_its_items_sorted_and_joined() {
        assert_eq!(
            starts(&Value::Set(vec!["b", "a"]), &text("a,b")),
            Truth::True
        );
        assert_eq!(
            starts(&Value::Set(vec!["a"]), &Value::Set(vec!["b"])),
            Truth::False
        );
        assert_eq!(starts(&Value::Set(vec![]), &text("-")), Truth::True);
        assert_eq!(starts(&Value::Contexts(3), &text("prod,test")), Truth::True);
    }

    #[test]
    fn bools_compare_as_true_and_false() {
        assert_eq!(equals(&Value::Bool(true), &text("true")), Truth::True);
        assert_eq!(
            subset(&text("a, b"), &Value::Set(vec!["a", "b", "c"])),
            Truth::True
        );
        assert_eq!(render(&Value::Bool(false)), "false");
        assert_eq!(render(&Value::Set(vec![])), "-");
    }
}
