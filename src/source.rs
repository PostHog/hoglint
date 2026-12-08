//! Source text as `CPython` reads it, line positions, and the parser entry point.

use crate::facts::Status;
use ruff_python_ast::{Mod, PythonVersion};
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

/// The oracle is `CPython` 3.14 `ast`: syntax that ruff gates on a newer version (lazy imports,
/// unpacking in comprehensions) is a syntax error here too.
pub(crate) fn parse_py314(text: &str, mode: Mode) -> Parsed<Mod> {
    ruff_python_parser::parse_unchecked(
        text,
        ParseOptions::from(mode).with_target_version(PythonVersion::PY314),
    )
}

/// The first error the parser met, earliest in the file, as `line L, column C: words`; None when
/// the text parses.
pub(crate) fn first_syntax_error(parsed: &Parsed<Mod>, text: &str) -> Option<String> {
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
    raw[..offset].split(|&b| b == b'\n').count()
}

/// UTF-8 text without a BOM and with `\n` line breaks, or why `CPython` rejects the file.
pub(crate) fn source_text(raw: &[u8]) -> Result<Cow<'_, str>, Failure> {
    let text = match std::str::from_utf8(raw) {
        Ok(text) => text,
        Err(error) => {
            let at = error.valid_up_to();
            let words = format!(
                "line {}: byte 0x{:02x} is not UTF-8",
                raw_line(raw, at),
                raw[at]
            );
            return Err(Failure::new(Status::DecodeError, words));
        }
    };
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    if let Some(at) = text.find('\0') {
        let words = format!("line {}: a null byte", raw_line(text.as_bytes(), at));
        return Err(Failure::new(Status::SyntaxError, words));
    }
    // CPython translates \r\n and lone \r to \n before tokenizing; columns stay the same.
    if text.contains('\r') {
        return Ok(Cow::Owned(text.replace("\r\n", "\n").replace('\r', "\n")));
    }
    Ok(Cow::Borrowed(text))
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
