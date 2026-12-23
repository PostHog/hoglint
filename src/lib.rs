//! L1 fact extractor (schema v3, its facts in `src/facts.rs`) on the ruff parser: the pure core.
//!
//! `extract` turns one file's bytes into a typed `FileRecord`; `record_line` encodes it.
//! Nothing here reads files, the clock or global state. The `hoglint-facts` binary is the
//! shell: arguments, file reading, the content-hash cache, output and the thread pool.

mod defs;
mod derive;
mod encode;
mod extract;
mod facts;
mod lookups;
mod loops;
mod members;
mod path;
mod self_attrs;
mod source;
mod strings;
mod value;
mod walker;

pub mod config;
pub mod link;
#[cfg(test)]
mod sources;

pub use config::{
    ENGINE_ID, ExtractConfig, FACTS_ID, Kind, Kinds, NATIVE_ID, SCHEMA_VERSION, hex, sha256_hex,
};
pub use encode::record_line;
pub use extract::{extract, inventory};
pub use facts::{
    Assign, Branch, Count, Def, DefKind, DottedStr, Facts, FileRecord, Import, Param, Ref, Site,
    Status, Tag, TextKey, UseKey, WatchedCall, WatchedKey, flags,
};
pub use value::{Keyword, Value};

#[cfg(test)]
mod tests;
