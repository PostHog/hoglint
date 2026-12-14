//! Source text as `CPython` reads it, line positions, and the parser entry point.

use crate::facts::Status;
use ruff_python_ast::visitor::source_order::{SourceOrderVisitor, TraversalSignal};
use ruff_python_ast::{AnyNodeRef, Mod, PythonVersion};
use ruff_python_parser::{Mode, ParseOptions, Parsed};
use ruff_text_size::{Ranged, TextSize};
use std::borrow::Cow;

/// Why a file has no facts: its status, and the words that say where and why.
pub(crate) struct Failure {
    pub status: Status,
    pub error: String,
}

impl Failure {
    fn new(status: Status, error: String) -> Failure {
        Failure { status, error }
    }
}

/// The deepest a tree may nest, in syntax nodes from the module down. The parser grows its own
/// stack (ruff's `stacker` feature); the extractor's walkers recurse on `WALK_STACK`, so a deeper
/// file is `too_deep`, an unreadable file, never a stack overflow. The deepest file in the case-study
/// monorepo nests 165 `ast` levels; `CPython` itself refuses 200 nested brackets and 100 indents.
pub(crate) const MAX_DEPTH: u32 = 1000;

/// The stack the extractor walks a file on (`extract`). A test walks the deepest tree of each shape
/// that `MAX_DEPTH` lets through on it in a debug build, whose frames are the largest.
pub(crate) const WALK_STACK: usize = 32 << 20;

/// Stack per token to drop a tree deeper than `MAX_DEPTH`: a tree is never deeper than it has
/// tokens, and dropping takes at most 140 bytes per token in a debug build (`f(` calls, 100,000
/// deep), so this leaves room for shapes not measured.
const DROP_STACK_PER_TOKEN: usize = 512;

/// The most stack a drop asks for, so no input asks for a stack in proportion to its size.
const DROP_STACK_MAX: usize = 256 << 20;

/// Drops a tree deeper than `MAX_DEPTH`. Dropping recurses as deep as the tree, so it runs on a
/// thread with a stack sized by the tree's tokens; comments and blank lines add bytes but no depth,
/// so they do not count. A tree that would need more than `DROP_STACK_MAX`, or whose thread cannot
/// start (an address-space limit, say), is leaked: memory a pathological file holds until the
/// process ends, never a crash.
fn drop_deep(parsed: Parsed<Mod>) {
    let tokens = (parsed.tokens().iter())
        .filter(|token| !token.kind().is_trivia())
        .count();
    let stack = DROP_STACK_PER_TOKEN.saturating_mul(tokens).max(1 << 20);
    if stack > DROP_STACK_MAX {
        std::mem::forget(parsed);
        return;
    }
    // The tree goes over a channel, so a thread that does not start never drops it here.
    let (send, receive) = std::sync::mpsc::channel::<Parsed<Mod>>();
    let dropper = std::thread::Builder::new()
        .name("hoglint-drop".to_owned())
        .stack_size(stack)
        .spawn(move || drop(receive.recv()));
    match dropper {
        Ok(dropper) => {
            // The receiver lives until the tree arrives, so the send cannot fail; a drop does not
            // panic.
            let _ = send.send(parsed);
            let _ = dropper.join();
        }
        Err(_) => std::mem::forget(parsed),
    }
}

/// Parses with the newest grammar the pinned parser knows, Python 3.15: it takes all 3.14 syntax
/// (the one removal ruff gates on, parenthesized keyword argument names, went in 3.8) plus PEP 810
/// lazy imports, unpacking in comprehensions and a unary plus in a `match` pattern. A lazy import
/// is an import like any other: the module runs at its first use, so it is a runtime edge.
/// Syntax newer than the parser stays a syntax error, so such a file is unreadable, never clean.
///
/// The tree comes back only when it parses and nests no deeper than `MAX_DEPTH`, so a caller can
/// walk it and drop it on any thread.
pub(crate) fn parse_source(text: &str, mode: Mode) -> Result<Parsed<Mod>, Failure> {
    let parsed = ruff_python_parser::parse_unchecked(
        text,
        ParseOptions::from(mode).with_target_version(PythonVersion::PY315),
    );
    let deep = Depth::first_too_deep(parsed.syntax());
    let failure = if let Some(error) = first_syntax_error(&parsed, text) {
        Failure::new(Status::SyntaxError, error)
    } else if let Some(offset) = deep {
        let line = LineIndex::new(text).line(offset);
        let words = format!("line {line}: nests deeper than {MAX_DEPTH} levels");
        Failure::new(Status::TooDeep, words)
    } else {
        return Ok(parsed);
    };
    if deep.is_some() {
        drop_deep(parsed);
    }
    Err(failure)
}

/// Counts nesting on the way down a tree and stops going down at `MAX_DEPTH`, so the count itself
/// never recurses deeper than that.
#[derive(Default)]
struct Depth {
    depth: u32,
    too_deep: Option<TextSize>,
}

impl Depth {
    /// Where the tree first nests deeper than `MAX_DEPTH`; None when it never does.
    fn first_too_deep(tree: &Mod) -> Option<TextSize> {
        let mut depth = Depth::default();
        depth.visit_mod(tree);
        depth.too_deep
    }
}

impl<'a> SourceOrderVisitor<'a> for Depth {
    fn enter_node(&mut self, node: AnyNodeRef<'a>) -> TraversalSignal {
        self.depth += 1;
        if self.too_deep.is_some() {
            return TraversalSignal::Skip;
        }
        if self.depth > MAX_DEPTH {
            self.too_deep = Some(node.start());
            return TraversalSignal::Skip;
        }
        TraversalSignal::Traverse
    }

    fn leave_node(&mut self, _node: AnyNodeRef<'a>) {
        self.depth -= 1;
    }
}

/// The first error the parser met, earliest in the file, as `line L, column C: words`; None when
/// the text parses.
fn first_syntax_error(parsed: &Parsed<Mod>, text: &str) -> Option<String> {
    let errors = parsed
        .errors()
        .iter()
        .map(|e| (e.start(), e.error.to_string()));
    let unsupported =
        (parsed.unsupported_syntax_errors().iter()).map(|e| (e.start(), e.to_string()));
    let (offset, words) = errors
        .chain(unsupported)
        .min_by_key(|(offset, _)| *offset)?;
    let (line, column) = LineIndex::new(text).pos(offset);
    Some(format!("line {line}, column {}: {words}", column + 1))
}

/// The 1-based line of a byte offset in raw bytes, for errors found before the text is decoded.
fn raw_line(raw: &[u8], offset: usize) -> usize {
    // A line ends at `\r\n`, `\r` or `\n`: count each `\n`, and each `\r` that no `\n` follows.
    let breaks = (raw[..offset].iter().enumerate())
        .filter(|&(i, &b)| b == b'\n' || (b == b'\r' && raw.get(i + 1) != Some(&b'\n')))
        .count();
    breaks + 1
}

/// A source encoding a PEP 263 coding cookie can name, of those that matter in practice.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Encoding {
    Utf8,
    Latin1,
    Cp1252,
    Ascii,
}

impl Encoding {
    /// The encoding of a cookie's name, after `CPython`'s normalization: case and runs of
    /// punctuation do not count, and `utf-8-*` and `latin-1-*` read as their base. None for a name
    /// this reader does not decode.
    fn named(name: &str) -> Option<Encoding> {
        let mut normal = String::new();
        for part in name
            .to_ascii_lowercase()
            .split(|c: char| !c.is_ascii_alphanumeric() && c != '.')
        {
            if !part.is_empty() {
                if !normal.is_empty() {
                    normal.push('_');
                }
                normal.push_str(part);
            }
        }
        if normal.starts_with("utf_8_") {
            return Some(Encoding::Utf8);
        }
        if ["latin_1_", "iso_8859_1_", "iso_latin_1_"]
            .iter()
            .any(|p| normal.starts_with(p))
        {
            return Some(Encoding::Latin1);
        }
        match normal.as_str() {
            "utf_8" | "utf8" | "u8" | "utf" | "cp65001" => Some(Encoding::Utf8),
            "latin_1" | "latin1" | "latin" | "l1" | "iso_8859_1" | "iso8859_1" | "8859"
            | "cp819" | "ibm819" | "iso_latin_1" | "iso_ir_100" | "csisolatin1" => {
                Some(Encoding::Latin1)
            }
            "cp1252" | "windows_1252" | "1252" => Some(Encoding::Cp1252),
            "ascii" | "us_ascii" | "646" | "us" | "cp367" | "ibm367" | "csascii" | "iso646_us" => {
                Some(Encoding::Ascii)
            }
            _ => None,
        }
    }
}

/// What cp1252 reads for the bytes 0x80 to 0x9f; `\0` for the five bytes it leaves undefined.
const CP1252_HIGH: [char; 32] = [
    '\u{20ac}', '\0', '\u{201a}', '\u{0192}', '\u{201e}', '\u{2026}', '\u{2020}', '\u{2021}',
    '\u{02c6}', '\u{2030}', '\u{0160}', '\u{2039}', '\u{0152}', '\0', '\u{017d}', '\0', '\0',
    '\u{2018}', '\u{2019}', '\u{201c}', '\u{201d}', '\u{2022}', '\u{2013}', '\u{2014}', '\u{02dc}',
    '\u{2122}', '\u{0161}', '\u{203a}', '\u{0153}', '\0', '\u{017e}', '\u{0178}',
];

/// The name a PEP 263 cookie gives on one line, as `CPython`'s tokenizer reads it: the line holds
/// only a comment, and the comment holds `coding:` or `coding=`, then the name.
fn cookie(line: &[u8]) -> Option<&[u8]> {
    let start = line
        .iter()
        .position(|&b| !matches!(b, b' ' | b'\t' | b'\x0c'))?;
    if line[start] != b'#' {
        return None;
    }
    let comment = &line[start..];
    let at = comment.windows(6).enumerate().find_map(|(i, w)| {
        let after = comment.get(i + 6)?;
        (w == b"coding" && matches!(after, b':' | b'=')).then_some(i + 7)
    })?;
    let rest = &comment[at..];
    let begin = rest
        .iter()
        .position(|&b| !matches!(b, b' ' | b'\t'))
        .unwrap_or(rest.len());
    let rest = &rest[begin..];
    let end = (rest.iter())
        .position(|&b| !(b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.')))
        .unwrap_or(rest.len());
    (end > 0).then(|| &rest[..end])
}

/// Whether a line holds code: anything but blanks and a comment. `CPython` stops looking for a
/// cookie after such a line.
fn holds_code(line: &[u8]) -> bool {
    (line.iter())
        .find(|&&b| !matches!(b, b' ' | b'\t' | b'\x0c' | b'\r'))
        .is_some_and(|&b| b != b'#')
}

/// The first physical line of `raw` without its line break, and the bytes after the break; None
/// for those when there is no break. A line ends at `\r\n`, `\r` or `\n`, as `CPython` reads it.
fn split_line(raw: &[u8]) -> (&[u8], Option<&[u8]>) {
    let Some(end) = raw.iter().position(|&b| matches!(b, b'\r' | b'\n')) else {
        return (raw, None);
    };
    let rest = &raw[end..];
    let rest = rest.strip_prefix(b"\r\n").unwrap_or(&rest[1..]);
    (&raw[..end], Some(rest))
}

/// The cookie of a file: on its first line, or on its second when the first holds no code.
fn coding_cookie(raw: &[u8]) -> Option<&[u8]> {
    let (first, rest) = split_line(raw);
    if let Some(name) = cookie(first) {
        return Some(name);
    }
    if holds_code(first) {
        return None;
    }
    let (second, _) = split_line(rest?);
    cookie(second)
}

impl Encoding {
    /// The text of `raw` in this encoding, or the line and byte it cannot decode.
    fn decode(self, raw: &[u8]) -> Result<Cow<'_, str>, (usize, u8, &'static str)> {
        let bad = |at: usize, name| (at, raw[at], name);
        match self {
            Encoding::Utf8 => std::str::from_utf8(raw)
                .map(Cow::Borrowed)
                .map_err(|error| bad(error.valid_up_to(), "UTF-8")),
            Encoding::Ascii => match raw.iter().position(|b| !b.is_ascii()) {
                Some(at) => Err(bad(at, "ASCII")),
                None => Ok(Cow::Borrowed(std::str::from_utf8(raw).unwrap_or_default())),
            },
            Encoding::Latin1 => Ok(raw
                .iter()
                .map(|&b| char::from(b))
                .collect::<String>()
                .into()),
            Encoding::Cp1252 => {
                let mut text = String::with_capacity(raw.len());
                for (at, &b) in raw.iter().enumerate() {
                    let c = match b {
                        0x80..=0x9f => CP1252_HIGH[usize::from(b - 0x80)],
                        _ => char::from(b),
                    };
                    if c == '\0' && b != 0 {
                        return Err(bad(at, "cp1252"));
                    }
                    text.push(c);
                }
                Ok(text.into())
            }
        }
    }
}

/// The encoding a file's bytes are in: UTF-8 unless a PEP 263 cookie names another. A cookie this
/// reader does not decode, or one that contradicts a UTF-8 BOM, is a decode error.
fn encoding_of(raw: &[u8], bom: bool) -> Result<Encoding, Failure> {
    let Some(name) = coding_cookie(raw) else {
        return Ok(Encoding::Utf8);
    };
    let name = String::from_utf8_lossy(name);
    let words = match Encoding::named(&name) {
        Some(Encoding::Utf8) => return Ok(Encoding::Utf8),
        Some(_) if bom => {
            format!("the coding cookie names {name}, and the file starts with a UTF-8 BOM")
        }
        Some(encoding) => return Ok(encoding),
        None => format!("the coding cookie names {name}, an encoding hoglint does not decode"),
    };
    Err(Failure::new(Status::DecodeError, words))
}

/// Text with `\n` line breaks, decoded as `CPython` decodes the file (a UTF-8 BOM, else a PEP 263
/// cookie, else UTF-8), or why `CPython` rejects it. Positions in the text are UTF-8 byte offsets,
/// as `CPython`'s `ast` columns are, whatever the file's encoding.
pub(crate) fn source_text(raw: &[u8]) -> Result<Cow<'_, str>, Failure> {
    let (raw, bom) = match raw.strip_prefix(b"\xef\xbb\xbf") {
        Some(rest) => (rest, true),
        None => (raw, false),
    };
    let encoding = encoding_of(raw, bom)?;
    let text = encoding.decode(raw).map_err(|(at, byte, name)| {
        let words = format!(
            "line {}: byte 0x{byte:02x} is not {name}",
            raw_line(raw, at)
        );
        Failure::new(Status::DecodeError, words)
    })?;
    if let Some(at) = text.find('\0') {
        let words = format!("line {}: a null byte", raw_line(text.as_bytes(), at));
        return Err(Failure::new(Status::SyntaxError, words));
    }
    // CPython translates \r\n and lone \r to \n before tokenizing; columns stay the same.
    if text.contains('\r') {
        return Ok(Cow::Owned(text.replace("\r\n", "\n").replace('\r', "\n")));
    }
    Ok(text)
}

pub(crate) struct LineIndex {
    starts: Vec<u32>,
}

impl LineIndex {
    /// The text is newline-normalized, so `\n` is the only line break.
    pub(crate) fn new(text: &str) -> LineIndex {
        let mut starts = vec![0];
        for (i, b) in text.bytes().enumerate() {
            if b == b'\n' {
                starts.push(i as u32 + 1);
            }
        }
        LineIndex { starts }
    }

    /// (1-based line, 0-based byte column).
    pub(crate) fn pos(&self, offset: TextSize) -> (i64, i64) {
        let off = offset.to_u32();
        let line = self.starts.partition_point(|&s| s <= off) - 1;
        (line as i64 + 1, i64::from(off - self.starts[line]))
    }

    pub(crate) fn line(&self, offset: TextSize) -> i64 {
        self.pos(offset).0
    }
}
