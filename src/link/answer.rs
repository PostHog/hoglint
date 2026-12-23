//! A file's work is stored as a section that names strings, not ids: the interner is local to a
//! process. `encode` and `decode` turn one into the other.

pub(crate) mod bindings;
pub mod candidates;
mod limits;
pub use limits::Limits;
pub(crate) mod projection;
pub mod views;
use super::intern::{Interner, Sid};
use super::produce::{EdgeRow, LimitSite, RegistryCall, range};
use super::resolve::Ent;
use super::scope::Res;
use super::surface::HandOut;

use rustc_hash::{FxHashMap, FxHashSet};

pub type BindingSite<'a> = (Sid, u32, u32, u32, Sid, &'a [Ent]);
/// The producer passes, in the order `Producers::run` runs them.
pub const PASSES: [&str; 13] = [
    "imports",
    "references",
    "read_classes",
    "stores",
    "values",
    "void_iter_reads",
    "sequences",
    "declarations",
    "strings",
    "dynamic_imports",
    "registry_calls",
    "limit_sites",
    "unparsed",
];
/// The index of each pass in `PASSES`.
pub mod pass {
    pub const IMPORTS: u8 = 0;
    pub const REFERENCES: u8 = 1;
    pub const READ_CLASSES: u8 = 2;
    pub const STORES: u8 = 3;
    pub const VALUES: u8 = 4;
    pub const VOID_ITER_READS: u8 = 5;
    pub const SEQUENCES: u8 = 6;
    pub const DECLARATIONS: u8 = 7;
    pub const STRINGS: u8 = 8;
    pub const DYNAMIC_IMPORTS: u8 = 9;
    pub const REGISTRY_CALLS: u8 = 10;
    pub const LIMIT_SITES: u8 = 11;
    pub const UNPARSED: u8 = 12;
}

/// Why a name's list is unread (`Producers::unread_causes`), as the link spells it.
pub const UNREAD_CAUSES: [&str; 3] = ["lazy", "bound", "rebound"];

/// The reads of a cached answer (`trace::Memo`), as (kind, module, name).
pub type MemoReads = Vec<(u8, Sid, Sid)>;

/// One write a file's producer made into the link's cross-file state.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Write {
    ReadClass(Sid, Sid),
    Defined(Sid, Sid),
    Sequence(Sid, Sid, Vec<Option<Ent>>),
    UnreadCause(Sid, Sid, u8),
    Bound(Sid, Sid),
    PathList(Sid, Sid),
    Rebound(Sid, Sid),
    /// `bound_name`'s memo, read as a declaration: the items and the reads that made them.
    Declared(Ent, Vec<Option<Ent>>, MemoReads),
    /// `bound_name`'s memo, read as a list.
    Attribute(Ent, Vec<Option<Ent>>, MemoReads),
    /// `registrable`'s memo.
    Registrable(Ent, bool, MemoReads),
    ComputedRead(Sid, Sid),
    ComputedLoad(Sid, String),
    RegistryCall(RegistryCall),
    MemberLoaders(Sid, Vec<String>),
    LimitSite(LimitSite),
    /// A limit 12 site of a registered item, which may sit in another file: the item, and the
    /// site with the base's line. A def's interface leaves positions out, so an edit that only
    /// moves the item still needs the site in the producer answer.
    ItemSite(Ent, LimitSite),
    ItemWrapper(String, String),
    Foreign(Sid, Sid),
    ClassStore(Ent, Sid),
    TouchedClass(Ent),
    TouchedModule(Sid),
    /// A class handed to a record constructor: (class, scope, line, callee); the owner is the
    /// file's.
    Handed(Ent, i32, u32, String, (bool, Option<Ent>)),
    BasedClass(Ent),
    Poisoned(Sid),
    /// A change that may reach every module, with its line when it is a cause
    /// (`Producers::poison_origins`).
    PoisonAll(Option<u32>),
    PathChanged,
    HooksTouched,
    PatchedBuiltin(String),
    /// `graph.symbols` gets (name, def kind) in the file.
    Symbol(Sid, u8),
    HandOut(Sid, HandOut),
}

/// What one pass did for one file: its writes, and its edges as a range of `FileWork::rows`.
#[derive(Clone, Debug, Default)]
pub struct Segment {
    pub pass: u8,
    pub ops: Vec<Write>,
    pub rows: (u32, u32),
}

/// A trace entry as the record writes it: (module, name, a bit per `trace::Kind`).
pub type TraceRow = (Sid, Sid, u32);

/// Everything the producers did for one analyzed file, and what they read: the segments in pass
/// order, the edges with their own `via` and `attrs` arenas (`file` and `owner` are set when the
/// edges are assembled), the trace and the cross-file writes, each merged by (module, name).
#[derive(Clone, Debug, Default)]
pub struct FileWork {
    pub demand: Vec<u32>,
    pub(crate) external: Vec<Ent>,
    pub segments: Vec<Segment>,
    pub rows: Vec<EdgeRow>,
    pub via: Vec<Ent>,
    pub attrs: Vec<(Sid, Sid)>,
    pub reads: Vec<TraceRow>,
    pub writes: Vec<TraceRow>,
}

impl FileWork {
    /// The segment of one pass, if the file did anything in it.
    pub fn segment(&self, pass: u8) -> Option<&Segment> {
        self.segments.iter().find(|segment| segment.pass == pass)
    }

    fn segment_mut(&mut self, pass: u8) -> &mut Segment {
        if self.segments.last().is_none_or(|last| last.pass != pass) {
            let at = self.rows.len() as u32;
            self.segments.push(Segment {
                pass,
                ops: Vec::new(),
                rows: (at, at),
            });
        }
        self.segments.last_mut().expect("pushed above")
    }

    /// Copies edge rows `rows` of a run's store into this file's work, as `pass`'s edges.
    pub fn take_rows(&mut self, pass: u8, rows: &[EdgeRow], via: &[Ent], attrs: &[(Sid, Sid)]) {
        if rows.is_empty() {
            return;
        }
        let start = self.rows.len() as u32;
        for row in rows {
            let mut row = *row;
            let (via_at, via_len) = row.via;
            let (attr_at, attr_len) = row.attrs;
            row.via = (self.via.len() as u32, via_len);
            self.via.extend_from_slice(range(via, (via_at, via_len)));
            row.attrs = (self.attrs.len() as u32, attr_len);
            self.attrs
                .extend_from_slice(range(attrs, (attr_at, attr_len)));
            self.rows.push(row);
        }
        let end = self.rows.len() as u32;
        let segment = self.segment_mut(pass);
        if segment.rows.1 == segment.rows.0 {
            segment.rows = (start, end);
        } else {
            segment.rows.1 = end;
        }
    }

    /// The edge rows of a segment.
    pub fn rows_of(&self, segment: &Segment) -> &[EdgeRow] {
        &self.rows[segment.rows.0 as usize..segment.rows.1 as usize]
    }
}

/// The capture of a run: which file and pass is producing, and each captured file's work.
#[derive(Default)]
pub struct Journal {
    pub on: bool,
    owner: Option<usize>,
    pass: u8,
    pub files: Vec<Option<FileWork>>,
}

impl Journal {
    pub fn new(on: bool, owners: usize) -> Journal {
        Journal {
            on,
            owner: None,
            pass: 0,
            files: if on { vec![None; owners] } else { Vec::new() },
        }
    }

    /// The file and pass the next writes belong to.
    pub fn begin(&mut self, owner: usize, pass: u8) {
        if self.on {
            self.owner = Some(owner);
            self.pass = pass;
        }
    }

    pub fn end(&mut self) {
        self.owner = None;
    }

    pub fn work(&mut self, owner: usize) -> &mut FileWork {
        self.files[owner].get_or_insert_with(FileWork::default)
    }

    /// A write by the file producing now.
    pub fn push(&mut self, op: Write) {
        if let Some(owner) = self.owner {
            let pass = self.pass;
            self.work(owner).segment_mut(pass).ops.push(op);
        }
    }

    /// A write by `owner` from a pass that runs outside any file's frame (`read_classes`).
    pub fn push_to(&mut self, owner: usize, pass: u8, op: Write) {
        if self.on {
            self.work(owner).segment_mut(pass).ops.push(op);
        }
    }
}

// ── sections ─────────────────────────────────────────────────────

/// Marks a section of this layout. A change to `Write`, `EdgeRow` or the trace kinds changes the
/// engine id, which names the store, so no reader meets a section of another layout.
pub const MAGIC: &[u8; 8] = b"HLSECT03";

/// A section's strings, then its body with strings as indexes into them.
struct Writer<'i> {
    include_dependencies: bool,
    it: &'i Interner,
    local: FxHashMap<Sid, u32>,
    /// Each string of the section: an interned one, or `Sid::MAX` for one in `texts`.
    strings: Vec<Sid>,
    owned: FxHashMap<String, u32>,
    texts: Vec<String>,
    body: Vec<u8>,
}

impl Writer<'_> {
    fn u8(&mut self, v: u8) {
        self.body.push(v);
    }
    fn u32(&mut self, v: u32) {
        self.body.extend_from_slice(&v.to_le_bytes());
    }
    fn i32(&mut self, v: i32) {
        self.u32(v as u32);
    }
    fn sid(&mut self, s: Sid) {
        let next = self.strings.len() as u32;
        let id = *self.local.entry(s).or_insert(next);
        if id == next {
            self.strings.push(s);
            self.texts.push(String::new());
        }
        self.u32(id);
    }
    fn text(&mut self, s: &str) {
        let next = self.strings.len() as u32;
        let id = *self.owned.entry(s.to_string()).or_insert(next);
        if id == next {
            self.strings.push(Sid::MAX);
            self.texts.push(s.to_string());
        }
        self.u32(id);
    }
    fn ent(&mut self, e: Ent) {
        self.sid(e.m);
        self.sid(e.s);
    }
    fn limit_site(&mut self, site: &LimitSite) {
        self.text(&site.path);
        self.u32(site.line);
        self.text(&site.limit);
        self.text(&site.scope);
        self.text(&site.operation);
        self.text(&site.what);
    }
    fn hand_out(&mut self, found: &HandOut) {
        self.sids(&found.handed);
        self.sids(&found.kept);
        self.u8(u8::from(found.unread));
        self.sids(&found.unknown);
        self.sids(&found.listed_private);
        self.sids(&found.unknown_values);
    }
    fn registry_call(&mut self, call: &RegistryCall) {
        self.text(&call.path);
        self.u32(call.line);
        self.text(&call.loader);
        self.text(&call.name);
        self.u8(u8::from(call.literal));
    }
    fn items(&mut self, items: &[Option<Ent>]) {
        self.u32(items.len() as u32);
        for item in items {
            match item {
                Some(ent) => {
                    self.u8(1);
                    self.ent(*ent);
                }
                None => self.u8(0),
            }
        }
    }
    fn reads(&mut self, reads: &MemoReads) {
        if !self.include_dependencies {
            self.u32(0);
            return;
        }
        // The recorder sorts by intern id. Fresh and cached facts can
        // assign different ids to the same spelling.
        let mut ordered = reads.clone();
        ordered.sort_unstable_by_key(|&(k, m, n)| (k, self.it.s(m), self.it.s(n)));
        self.u32(ordered.len() as u32);
        for (kind, module, name) in ordered {
            self.u8(kind);
            self.sid(module);
            self.sid(name);
        }
    }
    fn sids(&mut self, set: &FxHashSet<Sid>) {
        let mut items: Vec<&str> = set.iter().map(|&s| self.it.s(s)).collect();
        items.sort_unstable();
        self.u32(items.len() as u32);
        for item in items {
            self.text(item);
        }
    }

    #[expect(
        clippy::too_many_lines,
        reason = "one arm per kind of write, each a line or two"
    )]
    fn op(&mut self, op: &Write) {
        match op {
            Write::ReadClass(a, b) => self.pair(0, *a, *b),
            Write::Defined(a, b) => self.pair(1, *a, *b),
            Write::Sequence(a, b, items) => {
                self.pair(2, *a, *b);
                self.items(items);
            }
            Write::UnreadCause(a, b, cause) => {
                self.pair(3, *a, *b);
                self.u8(*cause);
            }
            Write::Bound(a, b) => self.pair(4, *a, *b),
            Write::PathList(a, b) => self.pair(5, *a, *b),
            Write::Rebound(a, b) => self.pair(6, *a, *b),
            Write::Declared(ent, items, reads) => {
                self.pair(7, ent.m, ent.s);
                self.items(items);
                self.reads(reads);
            }
            Write::Attribute(ent, items, reads) => {
                self.pair(8, ent.m, ent.s);
                self.items(items);
                self.reads(reads);
            }
            Write::Registrable(ent, found, reads) => {
                self.pair(9, ent.m, ent.s);
                self.u8(u8::from(*found));
                self.reads(reads);
            }
            Write::ComputedRead(a, b) => self.pair(10, *a, *b),
            Write::ComputedLoad(module, words) => {
                self.u8(11);
                self.sid(*module);
                self.text(words);
            }
            Write::RegistryCall(call) => {
                self.u8(12);
                self.registry_call(call);
            }
            Write::MemberLoaders(loader, members) => {
                self.u8(13);
                self.sid(*loader);
                self.u32(members.len() as u32);
                for member in members {
                    self.text(member);
                }
            }
            Write::LimitSite(site) => {
                self.u8(14);
                self.limit_site(site);
            }
            Write::ItemSite(item, site) => {
                self.u8(29);
                self.ent(*item);
                self.limit_site(site);
            }
            Write::ItemWrapper(item, wrapper) => {
                self.u8(15);
                self.text(item);
                self.text(wrapper);
            }
            Write::Foreign(a, b) => self.pair(16, *a, *b),
            Write::ClassStore(ent, attribute) => {
                self.pair(17, ent.m, ent.s);
                self.sid(*attribute);
            }
            Write::TouchedClass(ent) => self.pair(18, ent.m, ent.s),
            Write::TouchedModule(module) => {
                self.u8(19);
                self.sid(*module);
            }
            Write::Handed(ent, scope, line, callee, (replace, target)) => {
                self.pair(20, ent.m, ent.s);
                self.i32(*scope);
                self.u32(*line);
                self.text(callee);
                self.u8(u8::from(*replace));
                self.u8(u8::from(target.is_some()));
                if let Some(class) = target {
                    self.ent(*class);
                }
            }
            Write::BasedClass(ent) => self.pair(21, ent.m, ent.s),
            Write::Poisoned(module) => {
                self.u8(22);
                self.sid(*module);
            }
            Write::PoisonAll(origin) => {
                self.u8(23);
                self.u8(u8::from(origin.is_some()));
                self.u32(origin.unwrap_or_default());
            }
            Write::PathChanged => self.u8(24),
            Write::HooksTouched => self.u8(25),
            Write::PatchedBuiltin(name) => {
                self.u8(26);
                self.text(name);
            }
            Write::Symbol(name, kind) => {
                self.u8(27);
                self.sid(*name);
                self.u8(*kind);
            }
            Write::HandOut(module, found) => {
                self.u8(28);
                self.sid(*module);
                self.hand_out(found);
            }
        }
    }

    fn pair(&mut self, tag: u8, a: Sid, b: Sid) {
        self.u8(tag);
        self.sid(a);
        self.sid(b);
    }

    fn row(&mut self, work: &FileWork, row: &EdgeRow) {
        self.u8(row.kind);
        self.u8(res_code(row.res));
        self.u8(row.ctx);
        self.i32(row.scope);
        self.u32(row.line);
        self.u32(row.col);
        self.sid(row.surface);
        match row.target {
            Some(ent) => {
                self.u8(1);
                self.ent(ent);
            }
            None => self.u8(0),
        }
        self.sid(row.use_);
        let (at, len) = row.via;
        self.u32(len);
        for ent in range(&work.via, (at, len)) {
            self.ent(*ent);
        }
        let (at, len) = row.attrs;
        self.u32(len);
        for &(key, value) in range(&work.attrs, (at, len)) {
            self.sid(key);
            self.sid(value);
        }
    }

    fn trace(&mut self, rows: &[TraceRow]) {
        self.u32(rows.len() as u32);
        for &(module, name, kinds) in rows {
            self.sid(module);
            self.sid(name);
            self.u32(kinds);
        }
    }

    fn finish(self) -> Vec<u8> {
        let mut out = Vec::with_capacity(self.body.len() + 16 * self.strings.len());
        out.extend_from_slice(MAGIC);
        out.extend_from_slice(&(self.strings.len() as u32).to_le_bytes());
        for (at, sid) in self.strings.iter().enumerate() {
            let text = if *sid == Sid::MAX {
                self.texts[at].as_str()
            } else {
                self.it.s(*sid)
            };
            out.extend_from_slice(&(text.len() as u32).to_le_bytes());
            out.extend_from_slice(text.as_bytes());
        }
        out.extend_from_slice(&self.body);
        out
    }
}

fn res_code(res: Res) -> u8 {
    match res {
        Res::Resolved => 0,
        Res::Unresolved => 1,
        Res::External => 2,
        Res::NotApplicable => 3,
        Res::Candidates => 4,
    }
}

fn res_of(code: u8) -> Result<Res, String> {
    Ok(match code {
        0 => Res::Resolved,
        1 => Res::Unresolved,
        2 => Res::External,
        3 => Res::NotApplicable,
        4 => Res::Candidates,
        _ => return Err(format!("section: resolution code {code}")),
    })
}

/// One analyzed file's work as a section: its path and module, its segments with their edges,
/// its trace and its writes.
pub fn encode(it: &Interner, path: &str, module: Sid, work: &FileWork) -> Vec<u8> {
    section(it, path, module, work, true, true)
}

// A contributor row retains its writer even if a later definition hides it.
// Its place in a pass comes from the current scope order.
pub type Inputs = std::collections::BTreeMap<String, Vec<(String, u8, Write)>>;
pub type Questions = std::collections::BTreeSet<(String, String)>;

// Packing a row needs only the name. Format its bucket only when
// indexing or checking the complete address.
enum InputBucket {
    Flags,
    Lists(Sid),
    Give(super::trace::Kind, Sid),
}

impl InputBucket {
    fn text(self, it: &Interner) -> String {
        match self {
            Self::Flags => "flags".into(),
            Self::Lists(module) => lists_key(it.s(module)),
            Self::Give(kind, module) => give_key(kind, it.s(module)),
        }
    }
}

/// The input key of the path lists of `module`.
fn lists_key(module: &str) -> String {
    format!("lists/{module}")
}

/// The input key of what `module` gives of `kind`.
fn give_key(kind: super::trace::Kind, module: &str) -> String {
    format!("give/{}/{module}", kind.name())
}

fn input_address(op: &Write) -> Option<(InputBucket, Sid)> {
    use super::trace::Kind;
    use Write::{
        Attribute, BasedClass, Bound, ClassStore, ComputedLoad, ComputedRead, Declared, Defined,
        Foreign, HandOut, Handed, HooksTouched, ItemSite, ItemWrapper, LimitSite, MemberLoaders,
        PatchedBuiltin, PathChanged, PathList, PoisonAll, Poisoned, ReadClass, Rebound,
        Registrable, RegistryCall, Sequence, Symbol, TouchedClass, TouchedModule, UnreadCause,
    };
    let (kind, module, name) = match op {
        ReadClass(m, n) => (Kind::ReadClass, *m, *n),
        Foreign(m, _) => (Kind::Stored, *m, 0),
        ClassStore(e, _) => (Kind::ClassStored, e.m, e.s),
        TouchedClass(e) | Handed(e, ..) => (Kind::Touched, e.m, e.s),
        TouchedModule(m) => (Kind::TouchedModule, *m, 0),
        BasedClass(e) => (Kind::Based, e.m, e.s),
        Declared(e, ..) | Attribute(e, ..) | Registrable(e, ..) => (Kind::Memo, e.m, e.s),
        MemberLoaders(m, _) => (Kind::Loader, *m, 0),
        PathList(m, _) => return Some((InputBucket::Lists(*m), 0)),
        PoisonAll(_) | PathChanged | HooksTouched | PatchedBuiltin(_) | Poisoned(_) => {
            return Some((InputBucket::Flags, 0));
        }
        Defined(..) | Sequence(..) | UnreadCause(..) | Bound(..) | Rebound(..)
        | ComputedRead(..) | ComputedLoad(..) | RegistryCall(..) | LimitSite(..) | ItemSite(..)
        | ItemWrapper(..) | Symbol(..) | HandOut(..) => return None,
    };
    Some((InputBucket::Give(kind, module), name))
}

pub fn inputs(it: &Interner, file: &str, work: &FileWork, index: &mut Inputs) {
    for segment in &work.segments {
        // An unconditional poison already covers every module. Other
        // writers still retain their independent path-specific effects.
        let mut all = false;
        for op in &segment.ops {
            if matches!(op, Write::PoisonAll(_)) {
                all = true;
            }
            if all && matches!(op, Write::Poisoned(_)) {
                continue;
            }
            if let Some((bucket, _)) = input_address(op) {
                index.entry(bucket.text(it)).or_default().push((
                    file.to_owned(),
                    segment.pass,
                    op.clone(),
                ));
            }
        }
    }
}

pub fn questions(it: &Interner, module: Sid, work: &FileWork, queries: &mut Questions) {
    use super::trace::Kind;
    queries.insert((lists_key(it.s(module)), String::new()));
    for &(m, n, bits) in &work.reads {
        for kind in [
            Kind::Stored,
            Kind::ClassStored,
            Kind::ReadClass,
            Kind::Touched,
            Kind::TouchedModule,
            Kind::Based,
            Kind::Memo,
            Kind::Loader,
        ] {
            if bits & (1 << kind as u8) == 0 {
                continue;
            }
            let module = it.s(m);
            let name = if kind == Kind::Stored { "" } else { it.s(n) };
            queries.insert((give_key(kind, module), name.to_owned()));
            if kind == Kind::TouchedModule {
                for (i, _) in module.match_indices('.') {
                    queries.insert((give_key(kind, &module[..i]), String::new()));
                }
            }
        }
    }
}

pub fn pack_inputs(it: &Interner, rows: &mut [(String, u8, Write)]) -> Vec<u8> {
    rows.sort_by(|l, r| l.0.cmp(&r.0));
    let mut w = Writer::new(it, true);
    w.u32(rows.len() as u32);
    for (path, pass, op) in rows {
        w.text(path);
        w.u8(*pass);
        // Keep the address and byte extent ahead of the operation.
        // Another name in the same module need not decode this value.
        let (_, name) = input_address(op).expect("keyed writer");
        w.text(it.s(name));
        let at = w.body.len();
        w.u32(0);
        w.op(op);
        let n = (w.body.len() - at - 4) as u32;
        w.body[at..at + 4].copy_from_slice(&n.to_le_bytes());
    }
    w.finish()
}
pub fn unpack_inputs(it: &mut Interner, bytes: &[u8]) -> Result<Vec<(String, u8, Write)>, String> {
    matching_inputs(it, bytes, |_, _| true)
}

fn matching_inputs(
    it: &mut Interner,
    bytes: &[u8],
    mut accept: impl FnMut(&str, &str) -> bool,
) -> Result<Vec<(String, u8, Write)>, String> {
    let parsed = parse(bytes)?;
    let local = parsed.strings.iter().map(|s| it.intern(s)).collect();
    let mut r = Reader {
        body: bytes,
        at: parsed.body_at,
        local,
    };
    let mut out = Vec::new();
    for _ in 0..r.len()? {
        let path = r.text(it)?;
        let pass = r.u8()?;
        if pass as usize >= PASSES.len() {
            return Err("invalid input pass".into());
        }
        let name = it.s(r.sid()?);
        let size = r.len()?;
        if accept(&path, name) {
            let start = r.at;
            let op = r.op(it)?;
            if r.at - start != size || input_address(&op).is_none_or(|(_, id)| it.s(id) != name) {
                return Err("invalid writer extent".into());
            }
            out.push((path, pass, op));
        } else {
            r.bytes(size)?;
        }
    }
    if r.at != bytes.len() {
        return Err("unexpected input data".into());
    }
    Ok(out)
}

/// Read just the operation headers of a positive bucket, without
/// restoring any clean writer or decoding the values.
pub fn input_names(
    inputs: &std::collections::HashMap<String, Vec<u8>>,
) -> Result<Questions, String> {
    let mut result = Questions::new();
    let mut it = Interner::new();
    for (bucket, body) in inputs {
        matching_inputs(&mut it, body, |_, name| {
            result.insert((bucket.clone(), name.to_owned()));
            false
        })?;
    }
    Ok(result)
}

pub fn select_inputs(
    it: &mut Interner,
    inputs: &std::collections::HashMap<String, Vec<u8>>,
    queries: &Questions,
    dirty: &std::collections::BTreeSet<String>,
) -> Result<std::collections::HashMap<String, FileWork>, String> {
    let mut files = std::collections::HashMap::<String, FileWork>::new();
    for (bucket, bytes) in inputs {
        for (file, pass, op) in matching_inputs(it, bytes, |path, name| {
            !dirty.contains(path) && queries.contains(&(bucket.clone(), name.to_owned()))
        })? {
            // `matching_inputs` checked that the op is addressed by the name the filter asked for.
            let (group, _) = input_address(&op).ok_or("invalid input operation")?;
            if group.text(it) != *bucket {
                return Err("wrong input bucket".into());
            }
            let work = files.entry(file).or_default();
            if let Some(s) = work.segments.iter_mut().find(|s| s.pass == pass) {
                s.ops.push(op);
            } else {
                work.segment_mut(pass).ops.push(op);
            }
        }
    }
    Ok(files)
}

pub(super) fn outside(rows: &[EdgeRow]) -> impl Iterator<Item = Ent> + '_ {
    rows.iter()
        .filter(|r| r.kind == super::produce::INHERIT && r.res == Res::External)
        .filter_map(|r| r.target)
}

/// Only the variable-size candidate fields. The writer view holds
/// the offsets and the local string dictionary, fixed before freeze.
pub fn residual(it: &Interner, work: &FileWork) -> Vec<u8> {
    let mut w = Writer::new(it, true);
    for seg in &work.segments {
        for row in work
            .rows_of(seg)
            .iter()
            .filter(|r| !projection::selected(r.kind))
        {
            w.row(work, row);
        }
    }
    w.body
}
pub fn probes(it: &Interner, path: &str, module: Sid, work: &FileWork) -> Vec<u8> {
    // Keep the witness for the oracle and for removing a writer's old
    // contributions. The live graph needs only the output projection.
    section(it, path, module, work, true, false)
}

/// The oracle compares producer effects. A different set of probes leading to
/// the same answer changes its dependencies but does not change that result.
pub fn output_digest(it: &Interner, path: &str, module: Sid, work: &FileWork) -> String {
    crate::sha256_hex(&section(it, path, module, work, false, true))
}

/// A writer's section: its ops per pass, and with `include_rows` the edge rows of each pass,
/// else a count of none; with `include_dependencies` the files it demanded and its reads and
/// writes too.
fn section(
    it: &Interner,
    path: &str,
    module: Sid,
    work: &FileWork,
    include_dependencies: bool,
    include_rows: bool,
) -> Vec<u8> {
    let mut w = Writer::new(it, include_dependencies);
    if include_dependencies {
        w.u32(work.demand.len() as u32);
        for &file in &work.demand {
            w.u32(file);
        }
    }
    w.text(path);
    w.sid(module);
    w.u32(work.segments.len() as u32);
    for segment in &work.segments {
        w.u8(segment.pass);
        w.u32(segment.ops.len() as u32);
        for op in &segment.ops {
            w.op(op);
        }
        let rows = if include_rows {
            work.rows_of(segment)
        } else {
            &[]
        };
        w.u32(rows.len() as u32);
        for row in rows {
            w.row(work, row);
        }
    }
    if include_dependencies {
        w.trace(&work.reads);
        w.trace(&work.writes);
    }
    w.finish()
}

struct Reader<'b> {
    body: &'b [u8],
    at: usize,
    local: Vec<Sid>,
}

impl<'b> Reader<'b> {
    fn bytes(&mut self, n: usize) -> Result<&'b [u8], String> {
        let end = self.at.checked_add(n).filter(|&end| end <= self.body.len());
        let end = end.ok_or_else(|| "section: cut short".to_string())?;
        let body: &'b [u8] = self.body;
        let out = &body[self.at..end];
        self.at = end;
        Ok(out)
    }
    fn u8(&mut self) -> Result<u8, String> {
        Ok(self.bytes(1)?[0])
    }
    fn u32(&mut self) -> Result<u32, String> {
        let b = self.bytes(4)?;
        Ok(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }
    fn i32(&mut self) -> Result<i32, String> {
        Ok(self.u32()? as i32)
    }
    fn len(&mut self) -> Result<usize, String> {
        let n = self.u32()? as usize;
        if n > self.body.len() {
            return Err("section: a count past its end".to_string());
        }
        Ok(n)
    }
    fn sid(&mut self) -> Result<Sid, String> {
        let at = self.u32()? as usize;
        self.local
            .get(at)
            .copied()
            .ok_or_else(|| format!("section: string {at} of {}", self.local.len()))
    }
    fn text(&mut self, it: &Interner) -> Result<String, String> {
        Ok(it.s(self.sid()?).to_string())
    }
    fn ent(&mut self) -> Result<Ent, String> {
        Ok(Ent {
            m: self.sid()?,
            s: self.sid()?,
        })
    }
    fn limit_site(&mut self, it: &Interner) -> Result<LimitSite, String> {
        Ok(LimitSite {
            path: self.text(it)?,
            line: self.u32()?,
            limit: self.text(it)?,
            scope: self.text(it)?,
            operation: self.text(it)?,
            what: self.text(it)?,
        })
    }
    fn hand_out(&mut self) -> Result<HandOut, String> {
        Ok(HandOut {
            handed: self.sids()?,
            kept: self.sids()?,
            unread: self.u8()? == 1,
            unknown: self.sids()?,
            listed_private: self.sids()?,
            unknown_values: self.sids()?,
        })
    }
    fn registry_call(&mut self, it: &Interner) -> Result<RegistryCall, String> {
        Ok(RegistryCall {
            path: self.text(it)?,
            line: self.u32()?,
            loader: self.text(it)?,
            name: self.text(it)?,
            literal: self.u8()? == 1,
        })
    }
    fn items(&mut self) -> Result<Vec<Option<Ent>>, String> {
        let n = self.len()?;
        let mut out = Vec::with_capacity(n);
        for _ in 0..n {
            out.push(if self.u8()? == 1 {
                Some(self.ent()?)
            } else {
                None
            });
        }
        Ok(out)
    }
    fn reads(&mut self) -> Result<MemoReads, String> {
        let n = self.len()?;
        let mut out = Vec::with_capacity(n);
        for _ in 0..n {
            out.push((self.u8()?, self.sid()?, self.sid()?));
        }
        Ok(out)
    }
    fn sids(&mut self) -> Result<FxHashSet<Sid>, String> {
        let n = self.len()?;
        let mut out = FxHashSet::default();
        for _ in 0..n {
            out.insert(self.sid()?);
        }
        Ok(out)
    }

    fn op(&mut self, it: &Interner) -> Result<Write, String> {
        let tag = self.u8()?;
        Ok(match tag {
            0 => Write::ReadClass(self.sid()?, self.sid()?),
            1 => Write::Defined(self.sid()?, self.sid()?),
            2 => Write::Sequence(self.sid()?, self.sid()?, self.items()?),
            3 => {
                let (a, b) = (self.sid()?, self.sid()?);
                let cause = self.u8()?;
                if cause as usize >= UNREAD_CAUSES.len() {
                    return Err(format!("section: unread cause {cause}"));
                }
                Write::UnreadCause(a, b, cause)
            }
            4 => Write::Bound(self.sid()?, self.sid()?),
            5 => Write::PathList(self.sid()?, self.sid()?),
            6 => Write::Rebound(self.sid()?, self.sid()?),
            7 => Write::Declared(self.ent()?, self.items()?, self.reads()?),
            8 => Write::Attribute(self.ent()?, self.items()?, self.reads()?),
            9 => Write::Registrable(self.ent()?, self.u8()? == 1, self.reads()?),
            10 => Write::ComputedRead(self.sid()?, self.sid()?),
            11 => Write::ComputedLoad(self.sid()?, self.text(it)?),
            12 => Write::RegistryCall(self.registry_call(it)?),
            13 => {
                let loader = self.sid()?;
                let n = self.len()?;
                let mut members = Vec::with_capacity(n);
                for _ in 0..n {
                    members.push(self.text(it)?);
                }
                Write::MemberLoaders(loader, members)
            }
            14 => Write::LimitSite(self.limit_site(it)?),
            29 => Write::ItemSite(self.ent()?, self.limit_site(it)?),
            15 => Write::ItemWrapper(self.text(it)?, self.text(it)?),
            16 => Write::Foreign(self.sid()?, self.sid()?),
            17 => Write::ClassStore(self.ent()?, self.sid()?),
            18 => Write::TouchedClass(self.ent()?),
            19 => Write::TouchedModule(self.sid()?),
            20 => Write::Handed(
                self.ent()?,
                self.i32()?,
                self.u32()?,
                self.text(it)?,
                (
                    self.u8()? == 1,
                    (self.u8()? == 1).then(|| self.ent()).transpose()?,
                ),
            ),
            21 => Write::BasedClass(self.ent()?),
            22 => Write::Poisoned(self.sid()?),
            23 => {
                let (cause, line) = (self.u8()? == 1, self.u32()?);
                Write::PoisonAll(cause.then_some(line))
            }
            24 => Write::PathChanged,
            25 => Write::HooksTouched,
            26 => Write::PatchedBuiltin(self.text(it)?),
            27 => Write::Symbol(self.sid()?, self.u8()?),
            28 => Write::HandOut(self.sid()?, self.hand_out()?),
            _ => return Err(format!("section: write kind {tag}")),
        })
    }

    fn row(&mut self, work: &mut FileWork) -> Result<EdgeRow, String> {
        let kind = self.u8()?;
        let res = res_of(self.u8()?)?;
        let ctx = self.u8()?;
        let scope = self.i32()?;
        let line = self.u32()?;
        let col = self.u32()?;
        let surface = self.sid()?;
        let target = if self.u8()? == 1 {
            Some(self.ent()?)
        } else {
            None
        };
        let use_ = self.sid()?;
        let n = self.len()?;
        let via = (work.via.len() as u32, n as u32);
        for _ in 0..n {
            let ent = self.ent()?;
            work.via.push(ent);
        }
        let n = self.len()?;
        let attrs = (work.attrs.len() as u32, n as u32);
        for _ in 0..n {
            let pair = (self.sid()?, self.sid()?);
            work.attrs.push(pair);
        }
        Ok(EdgeRow {
            kind,
            res,
            ctx,
            pass: 0,
            scope,
            file: 0,
            owner: 0,
            line,
            col,
            surface,
            target,
            use_,
            via,
            attrs,
        })
    }

    fn trace(&mut self) -> Result<Vec<TraceRow>, String> {
        let n = self.len()?;
        let mut out = Vec::with_capacity(n);
        for _ in 0..n {
            out.push((self.sid()?, self.sid()?, self.u32()?));
        }
        Ok(out)
    }
}

/// A section's file: its path, its module and its work, its strings interned into `it`.
pub struct Decoded {
    pub path: String,
    pub module: Sid,
    pub work: FileWork,
}

/// A section whose string table is read and checked: its strings, and where its body starts.
/// Parsing needs no interner, so sections parse in parallel; `decode` then reads the body.
pub struct Parsed<'b> {
    pub strings: Vec<&'b str>,
    bytes: &'b [u8],
    body_at: usize,
}

/// Reads a section's string table. An error names what is wrong: the caller treats the record
/// as unreadable, never as an empty answer.
pub fn parse(bytes: &[u8]) -> Result<Parsed<'_>, String> {
    if bytes.len() < MAGIC.len() + 4 || &bytes[..MAGIC.len()] != MAGIC {
        return Err("section: not a section of this layout".to_string());
    }
    let mut head = Reader {
        body: bytes,
        at: MAGIC.len(),
        local: Vec::new(),
    };
    let count = head.len()?;
    let mut strings = Vec::with_capacity(count);
    for _ in 0..count {
        let n = head.len()?;
        let text = std::str::from_utf8(head.bytes(n)?)
            .map_err(|e| format!("section: a string that is no UTF-8: {e}"))?;
        strings.push(text);
    }
    Ok(Parsed {
        strings,
        bytes,
        body_at: head.at,
    })
}

/// Dirty files need the last demand but none of the old effects.
pub fn seed(bytes: &[u8]) -> Result<Vec<u32>, String> {
    let mut r = Reader {
        body: bytes,
        at: parse(bytes)?.body_at,
        local: Vec::new(),
    };
    (0..r.len()?).map(|_| r.u32()).collect()
}

/// Reads a parsed section's body, its strings interned as `local` (one id per string of
/// `Parsed::strings`, in order).
pub fn decode(it: &Interner, parsed: &Parsed<'_>, local: Vec<Sid>) -> Result<Decoded, String> {
    if local.len() != parsed.strings.len() {
        return Err("section: its strings are not the strings it names".to_string());
    }
    let bytes = parsed.bytes;
    let mut r = Reader {
        body: bytes,
        at: parsed.body_at,
        local,
    };
    let mut work = FileWork::default();
    for _ in 0..r.len()? {
        work.demand.push(r.u32()?);
    }
    let path = r.text(it)?;
    let module = r.sid()?;
    let segments = r.len()?;
    for _ in 0..segments {
        let pass = r.u8()?;
        if pass as usize >= PASSES.len() {
            return Err(format!("section: pass {pass}"));
        }
        let n = r.len()?;
        let mut ops = Vec::with_capacity(n);
        for _ in 0..n {
            ops.push(r.op(it)?);
        }
        let n = r.len()?;
        let start = work.rows.len() as u32;
        for _ in 0..n {
            let mut row = r.row(&mut work)?;
            row.pass = pass;
            work.rows.push(row);
        }
        work.segments.push(Segment {
            pass,
            ops,
            rows: (start, work.rows.len() as u32),
        });
    }
    work.reads = r.trace()?;
    work.writes = r.trace()?;
    if r.at != bytes.len() {
        return Err("section: bytes past its end".to_string());
    }
    Ok(Decoded { path, module, work })
}

impl<'a> Writer<'a> {
    fn new(it: &'a Interner, include_dependencies: bool) -> Self {
        Self {
            include_dependencies,
            it,
            local: FxHashMap::default(),
            strings: Vec::new(),
            owned: FxHashMap::default(),
            texts: Vec::new(),
            body: Vec::new(),
        }
    }
}
/// A set write is completely described by its key and presence. Only
/// writes carrying data need a payload digest. Keep multiple operations
/// on one slot in emission order, using the journal's local string table.
pub fn write_values<'a>(it: &'a Interner, work: &FileWork) -> Vec<(&'a str, &'a str, u32, String)> {
    use super::trace::Kind;
    let mut payloads = FxHashMap::default();
    for op in work.segments.iter().flat_map(|segment| &segment.ops) {
        // The writes a payload describes, keyed as their inputs are (`input_address`).
        let Some((InputBucket::Give(kind, module), name)) = input_address(op) else {
            continue;
        };
        if !matches!(
            kind,
            Kind::Memo | Kind::ClassStored | Kind::Touched | Kind::Loader
        ) {
            continue;
        }
        payloads
            .entry((module, name, kind))
            .or_insert_with(|| Writer::new(it, false))
            .op(op);
    }
    let mut values = Vec::new();
    for &(module, name, mask) in &work.writes {
        for kind in Kind::ALL {
            let bit = 1 << kind as u8;
            if mask & bit == 0 {
                continue;
            }
            let value = payloads
                .remove(&(module, name, kind))
                .map_or_else(String::new, |w| crate::sha256_hex(&w.finish()));
            values.push((it.s(module), it.s(name), bit, value));
        }
    }
    values
}
/// Resolve section-local strings once for the current link. An answer
/// belongs to the selected source, never to its old owner ordinal.
pub(super) fn restore(
    it: &mut Interner,
    facts: &super::facts::FactSet,
    scopes: &[super::scope::Scope],
    stored: &std::collections::HashMap<String, Vec<u8>>,
) -> Result<Vec<Option<FileWork>>, String> {
    use rayon::prelude::*;
    if stored.is_empty() {
        return Ok(Vec::new());
    }
    let path = |scope: &super::scope::Scope| facts.files[scope.file as usize].path.as_ref();
    let parsed = scopes
        .par_iter()
        .map(|scope| stored.get(path(scope)).map(|data| parse(data)).transpose())
        .collect::<Result<Vec<_>, _>>()?;
    let locals: Vec<_> = parsed
        .iter()
        .map(|section| {
            section
                .as_ref()
                .map(|p| p.strings.iter().map(|s| it.intern(s)).collect())
        })
        .collect();
    parsed
        .into_par_iter()
        .zip(locals)
        .zip(scopes)
        .map(|((parsed, local), scope)| {
            let (Some(parsed), Some(local)) = (parsed, local) else {
                return Ok(None);
            };
            let decoded = decode(it, &parsed, local)?;
            if decoded.path != path(scope) || decoded.module != scope.module {
                return Err("stored answer belongs to another source".into());
            }
            Ok(Some(decoded.work))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::link::produce::{EdgeRow, LimitSite, RegistryCall};
    use crate::link::{intern::EMPTY, trace::Kind};

    /// A file's work with one write of every kind and two edges, in `it`'s strings.
    fn sample(it: &mut Interner) -> FileWork {
        let mut s = |text: &str| it.intern(text);
        let (m, n, c) = (s("pkg.mod"), s("NAME"), s("Class"));
        let ent = Ent { m, s: c };
        let handed: FxHashSet<Sid> = [s("a"), s("b")].into_iter().collect();
        let ops = vec![
            Write::ReadClass(m, c),
            Write::Defined(m, n),
            Write::Sequence(m, n, vec![Some(ent), None]),
            Write::UnreadCause(m, n, 2),
            Write::Bound(m, n),
            Write::PathList(m, n),
            Write::Rebound(m, n),
            Write::Declared(ent, vec![None], vec![(0, m, n)]),
            Write::Attribute(ent, vec![Some(ent)], vec![]),
            Write::Registrable(ent, true, vec![(24, m, c)]),
            Write::ComputedRead(m, n),
            Write::ComputedLoad(m, "load words".to_string()),
            Write::RegistryCall(RegistryCall {
                path: "pkg/mod.py".to_string(),
                line: 3,
                loader: "pkg.load".to_string(),
                name: "name:X".to_string(),
                literal: false,
            }),
            Write::MemberLoaders(s("pkg.load"), vec!["pkg.a".to_string()]),
            Write::LimitSite(LimitSite {
                path: "pkg/mod.py".to_string(),
                line: 4,
                limit: "limit-12".to_string(),
                scope: String::new(),
                operation: "op".to_string(),
                what: "what".to_string(),
            }),
            Write::ItemSite(
                ent,
                LimitSite {
                    path: "pkg/acts.py".to_string(),
                    line: 9,
                    limit: "limit-12".to_string(),
                    scope: "run".to_string(),
                    operation: "op".to_string(),
                    what: "what".to_string(),
                },
            ),
            Write::ItemWrapper("pkg/mod.py".to_string(), "pkg/wrap.py".to_string()),
            Write::Foreign(m, n),
            Write::ClassStore(ent, n),
            Write::TouchedClass(ent),
            Write::TouchedModule(m),
            Write::Handed(ent, -1, 7, "pkg.make".to_string(), (false, Some(ent))),
            Write::BasedClass(ent),
            Write::Poisoned(m),
            Write::PoisonAll(Some(4)),
            Write::PoisonAll(None),
            Write::PathChanged,
            Write::HooksTouched,
            Write::PatchedBuiltin("open".to_string()),
            Write::Symbol(n, 1),
            Write::HandOut(
                m,
                HandOut {
                    handed,
                    unread: true,
                    ..HandOut::default()
                },
            ),
        ];
        let row = EdgeRow {
            kind: 1,
            res: Res::Resolved,
            ctx: 2,
            pass: pass::IMPORTS,
            scope: -1,
            file: 0,
            owner: 0,
            line: 5,
            col: 6,
            surface: n,
            target: Some(ent),
            use_: EMPTY,
            via: (0, 1),
            attrs: (0, 1),
        };
        let other = EdgeRow {
            pass: pass::UNPARSED,
            target: None,
            res: Res::Unresolved,
            via: (0, 0),
            attrs: (0, 0),
            ..row
        };
        let mut work = FileWork::default();
        work.take_rows(pass::IMPORTS, &[row], &[ent], &[(n, c)]);
        work.segment_mut(pass::STORES).ops = ops;
        work.take_rows(pass::UNPARSED, &[other], &[], &[]);
        work.reads = vec![(m, n, 0b101)];
        work.writes = vec![(m, c, 1 << Kind::Memo as u8)];
        work
    }

    #[test]
    fn same_writer_and_keys_different_values() {
        let mut it = Interner::new();
        let mut work = sample(&mut it);
        let class = it.intern("Class");
        let kinds = [Kind::Memo, Kind::Touched, Kind::ClassStored];
        work.writes = vec![
            (
                it.intern("pkg.mod"),
                class,
                kinds.iter().fold(0, |mask, kind| mask | (1 << *kind as u8)),
            ),
            (it.intern("pkg.load"), EMPTY, 1 << Kind::Loader as u8),
        ];
        let before = write_values(&it, &work);
        for op in work
            .segments
            .iter_mut()
            .flat_map(|segment| &mut segment.ops)
        {
            match op {
                Write::Declared(_, items, _) => items.clear(),
                Write::Handed(_, _, line, ..) => *line += 1,
                Write::ClassStore(_, attr) => *attr = class,
                Write::MemberLoaders(_, members) => members.push("pkg.b".into()),
                _ => {}
            }
        }
        let after = write_values(&it, &work);
        assert_eq!(before.len(), 4);
        assert_eq!(after.len(), 4);
        for ((m, n, k, old), (module, name, kind, new)) in before.into_iter().zip(after) {
            assert_eq!((m, n, k), (module, name, kind));
            assert_ne!(old, new);
        }
    }

    fn round_trip(bytes: &[u8]) -> Result<(Interner, Decoded), String> {
        let mut it = Interner::new();
        let parsed = parse(bytes)?;
        let local = parsed.strings.iter().map(|text| it.intern(text)).collect();
        let decoded = decode(&it, &parsed, local)?;
        Ok((it, decoded))
    }

    #[test]
    fn memo_read_encoding_ignores_intern_order() {
        fn section(names: [&str; 2]) -> Vec<u8> {
            let mut it = Interner::new();
            let m = it.intern("pkg.mod");
            let s = it.intern("value");
            let reads = names.map(|name| (0, m, it.intern(name))).to_vec();
            let mut work = FileWork::default();
            work.segment_mut(pass::STORES)
                .ops
                .push(Write::Registrable(Ent { m, s }, true, reads));
            encode(&it, "pkg/mod.py", m, &work)
        }

        assert_eq!(section(["list", "dict"]), section(["dict", "list"]));
    }

    #[test]
    fn a_section_reads_back_as_the_work_it_holds_in_another_process_strings() {
        let mut it = Interner::new();
        it.intern("a string only the writer has");
        let work = sample(&mut it);
        let module = it.intern("pkg.mod");
        let bytes = encode(&it, "pkg/mod.py", module, &work);
        let (other, decoded) = round_trip(&bytes).expect("a whole section reads");
        assert_eq!(decoded.path, "pkg/mod.py");
        assert_eq!(other.s(decoded.module), "pkg.mod");
        assert_eq!(decoded.work.segments.len(), 3);
        assert_eq!(decoded.work.rows.len(), 2);
        // The same work in the reader's strings encodes to the same bytes.
        assert_eq!(
            encode(&other, &decoded.path, decoded.module, &decoded.work),
            bytes
        );
    }

    #[test]
    fn a_damaged_section_is_an_error_never_an_empty_answer() {
        let mut it = Interner::new();
        let work = sample(&mut it);
        let module = it.intern("pkg.mod");
        let bytes = encode(&it, "pkg/mod.py", module, &work);
        for cut in [4, MAGIC.len() + 2, bytes.len() / 2, bytes.len() - 1] {
            assert!(round_trip(&bytes[..cut]).is_err(), "cut at {cut}");
        }
        let mut longer = bytes.clone();
        longer.push(0);
        assert!(round_trip(&longer).is_err());
        let mut other_layout = bytes;
        other_layout[7] = b'9';
        assert!(round_trip(&other_layout).is_err());
    }
}
