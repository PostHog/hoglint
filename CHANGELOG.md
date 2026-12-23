# Changelog

## Unreleased

**The pre-commit hook checks only the staged files.** `hoglint check --index --lines` judges the
files a commit stages against an index of the repository, kept under Hoglint's cache and shared by
all worktrees of a clone. On a large repository, a commit that took about 12 s takes about 2 s. The
first check of each policy builds the index and is slower than a full check. Rules that need more
than the staged files wait for `hoglint compare` at the push and in CI, and the output says how
many. When the index cannot decide, Hoglint runs the full check itself. `HOGLINT_NO_ANSWER_CACHE=1`
turns the index off. See `hoglint help hook`, "The quick check".

**The compact hook file moves to format 3.** `lines.focus` says which check ran and why. After a
quick check the counts off the staged lines are `null`, because nothing judged them. A reader that
accepts only format 2 must accept 3.

**`check --index --lines --json` moves to format 4.** After a quick check, the counts off the staged
lines are `null` there too: `lines.outside` and the `outside` of each `lines.by_rule` entry. A reader
that accepts only format 1 must accept 4 (the compact file uses 2 and 3). `compare --json`, and
`check --json` without `--lines`, stay on format 1.

**The quick check keeps its data in two new cache folders,** `changes/` and `focused/`. `changes/`
holds at most 2 GB.

**The first check after upgrading extracts facts again.** Changes to the fact reader
give the cache a new key. Later checks reuse those records across edits.

**A script's main block no longer leaves other files unread.** Code under
`if __name__ == "__main__":` that passes on a module it computes, such as a walk over
`sys.modules.values()`, is listed for a person's review, as the same code in a function is. Before,
one such line could block a change with hundreds of unknowns in files it did not touch.

**When one line leaves every module unread, the report names it.** `check`, `compare` and the CI
summary print the file and line once, under the verdict. The JSON of `check` has it as
`unread_modules`, a new key that is there only in that case. No exit code changes.

## 0.3.13

**The background warm also stores the pushed commit's summary.** After the merge base,
`hoglint hook warm` stores the summary of HEAD that `hoglint compare --head` reads, so a push after
a warm scans neither side, also when the pre-commit hook stores no summary of its own. At most two
of these scans run at once on a machine, and a warm whose HEAD moved on to a newer commit scans
nothing (`superseded`). `hoglint hook pre-push` waits for a running warm of the pushed commit only
while that warm should end before a scan of its own, by the times this machine recorded; else it
runs compare at once. The hook outcome objects move to format 2: the warm gains `head`,
`head_outcome`, `head_reason`, `head_seconds` and `base_seconds` (the merge base's part, which
`duration_seconds` measured alone before), and its exit code covers the head; the pre-push
gains `head_waited_seconds`.

**Checks spend less time linking dynamic imports.** Before it trusts a module-level dict
that a loader reads, the check makes sure no other file can reach that dict. It now collects the
other files' dotted names that could name any such dict once per check, instead of copying every
name in every other file for each loader call. Reports are unchanged.

**Facts survive version-only releases.** A release that changes no extractor source and no
dependency keeps the fact cache, so the first check after such an upgrade extracts nothing
again. The facts id hashes Cargo.lock without the version lines of Hoglint's own packages;
the native and engine ids still hash the whole lockfile. The release that ships this starts
one new fact namespace.

## 0.3.12

**Compare uses the base lock for hash-checked installs.** Project-wide uv constraints and
release cutoffs no longer block a locked wheel. Verified installs read only index names and
URLs from the base commit's `uv.toml` or `pyproject.toml`, so named-index credentials in
`UV_INDEX_<NAME>_USERNAME` and `UV_INDEX_<NAME>_PASSWORD` work for locked registries.
They ignore environment overrides for config, release dates and dependencies.
Wheels may come from any registry in the locked dependency graph. Each package still
needs one pin and hashes, and source builds remain disabled. Hashless installs and explicit `[engine] install` commands are unchanged.

## 0.3.11

**`compare` checks the base engine and its dependencies against the base lock.** The default
installer requires matching wheels and reuses an install only for the same locked requirements.
An ambiguous pin, a missing hash in a partially hashed set, a hash mismatch or a missing compatible
wheel makes `compare` exit 3 and name the package.
Locks without hashes and explicit `[engine] install` commands keep their previous behavior.

**Hoglint reads the project's environment, not the one it runs in.** The third-party sources that
`[discovery] external` names, the builtin names and the packages a provider imports now come from
the project's Python, so `uvx --from hoglint==<pin> hoglint check` reads Django from the project's
venv as a run inside it does. The project's Python is the new `[discovery] python` key (a path to an
interpreter, relative to the repo root or absolute), else `$VIRTUAL_ENV` when it is set, else
`.venv` in the repo when it is a venv, else the interpreter Hoglint runs in, as before. A
`[discovery] python` that does not exist is a config error, and so is a set `$VIRTUAL_ENV`, or a
`.venv` with `pyvenv.cfg`, whose interpreter is missing or a dangling link. A `.venv` that git
tracks, or a link from `.venv` into the repo, is never run; the missing-external message says so. `[discovery] python` is trusted like
`[engine] install`: Hoglint runs it. Inside the project's venv nothing changes.

**`compare` runs a pinned base engine under the project's Python, with its own dependencies.**
`{python}` in `[engine] install` is now the project's Python, so an older engine installed for the
base reads the same third-party sources as the head, also when the head runs through `uvx`. The
default `[engine] install` no longer passes `--no-deps`: the engine's dependencies go into its
install, kept per Python version under `engines/`, so the project's venv need not hold
them. A custom `[engine] install` with `--no-deps` must drop it. A project's Python that the pinned
engine does not support makes `compare` exit 3 with a message that names both versions.

**A stored summary is reused only for the builtin names it read.** A summary now records the
project's Python's builtin names, and one of another Python version is a store miss, as a name can
be a builtin in one and not in the other. Summaries of older engines are read as before.

**A commit check pays less before it starts.** A staged check reuses parsed config, policy and
ledger values by their content, reuses staged inputs equal to the ones it last verified, lists the
tree once, and loads ownership providers and unused modules only when it needs them.
`check --index --lines --json-out` writes a compact line report, `format` 2, with the fields the
hook's reader uses and owners only for its rows; `--json` and every other output are unchanged.
On PostHog a commit with no Python change goes from about 4 s to under 1 s, and a one-file commit
from about 21 s to about 17 s.

**A commit check runs on four threads.** A staged run (`check --index`, as the pre-commit hook runs
it) and the baseline it starts take four worker threads instead of one. On PostHog a full commit
check goes from about 20 s to about 16 s at the same CPU and memory. `HOGLINT_THREADS` still sets
the count.

## 0.3.10

**A lazy facade import is read when its map decides the module.** A module `__getattr__` that looks
the name up in a module-level dict and passes `importlib.import_module` a literal prefix plus the
value it found is read as one edge per module the map names, not as an unresolved dynamic import.
It stays unresolved whenever the loaded name can differ: a `.get` default or another branch that
builds the path, a map or prefix bound twice or through `global`, a map another file imports,
writes into or may reach through a star import, and a prefix rebound anywhere along its import chain.

**A relative load of a fixed name is read.** `import_module(".api", __name__)` and the
`package=__name__` form in a package's `__init__` resolve as `from . import api` does, unless the
package's `__name__` can change: a write in the file, a write from another file, or a star import.

**A registry loader that imports the name its caller passes reads as its registries' files.** In a
function a `[registries]` entry declares as its loader, an import of a handed name, or of a literal
head, one handed piece and a literal rest that spell the glob's wildcard segment, is an edge to
every file of the registry, so the callers need no registry name. One loader may serve several
registries this way. A path that can name a module outside the glob stays unresolved.

**The fact store layout moves to version 7**, so facts are extracted once more after the upgrade.

## 0.3.9

**Hoglint now uses Meteorjson to read and write JSON.**

## 0.3.8

**A computed path whose head is a known name is read, not unknown.** An f-string that starts with an
imported module's `__name__`, an imported class's `__module__`, a file-scope constant bound once to
one of those, or the file's own `__name__` is read as its dotted path, so
`patch(f"{MODULE}._today")` next to `MODULE = module.__name__` is an edge to that module. It stays
unknown whenever the name may differ at run time: a parameter, local or loop variable of the same
name, a rebound or `global`-written constant, a step of the import chain bound in more than one
branch, or a module whose `__name__` is written or may come from a star import.

**An object is not a path.** An imported container built with `dict(...)` or `list(...)` in a
first-party module, and a conditional whose branches read objects, are objects, so
`patch.dict(module.TABLE)` is no unknown.

**The fact store layout moves to version 5**, so facts are extracted once more after the upgrade.

## 0.3.7

**Hooks and CI get their own commands.** `hoglint hook warm` checks a merge base in the background
under a lock, so a later push reads it from the store; `hoglint hook pre-push` judges one pushed
commit, waits a bounded time for a running warm, and writes a versioned outcome. `hoglint ci report`
renders check or compare JSON as GitHub annotations on changed lines, a step summary and a readable
log, and `hoglint ci facts stage` and `install` carry the fact databases between CI runs, checking
an untrusted archive member by member. A repository's hooks and workflow keep only what is theirs:
the per-commit pin, transfer, credentials and provenance. `hoglint help hook` and `hoglint help ci`
document them.

**A file the engine cannot read is never clean.** A syntax error, a decode error and a file nested
deeper than 1,000 levels are each an unreadable file that makes the run incomplete. The extractor
parses with the Python 3.15 grammar and honors a source encoding declaration.

**More import channels reach the closure.** A computed path or patch target the link cannot read is
an unresolved `dynamic-import` edge, a name bound in several runtime branches follows every binding,
and the closure follows the run's import pairs, the `else` branch of `if TYPE_CHECKING:` included.

**Policy mistakes are reported, not silently empty.** A selector that reads an undeclared
`edge.<name>` is refused, and a policy glob that matches no file is a stale name (`expected = false`
opts an entry out). The edge attributes that shadowed `kind` and `label` are now `field_kind` and
`target_label`. `query --json` carries a format key.

**Runs read exactly their inputs.** Policy data files are run inputs, read from the snapshot. An
installed engine refuses a tree that pins another version, a base whose config pins no Hoglint
leaves `compare` undecided, and a declared external package the interpreter lacks is an unknown that
names it. An exception never makes a level pass. A module and a package with one name resolve to the
package, as Python imports it. Providers read only inside the scanned tree.

**The ledger merges more easily.** Its header no longer names the policy (an older `policy=` token
is read and ignored), so two branches that change the policy no longer conflict on it. A ledger with
conflict markers is one problem, `ledger-conflict`, fixed by taking the base branch's ledger and
running `hoglint check --write-ledger`, which starts from HEAD's ledger. A target renamed or split
on its own side is a retarget, admitted for review, and `compare --json` lists the rows a person
reviews.

**`compare` fails the right way.** A base engine that cannot run leaves the change not judged (exit
3, not 2). SIGTERM unwinds the run, removes the base checkout and exits 3. The base checkout gets
neither git's hook environment nor the repository's git hooks. Compare's JSON says when a stored
summary stood in for a scan.

**The cache prune keeps engine installs and extractors whole**, and the glob dialect lives in one
table both implementations answer, so Rust no longer reads a non-name brace as a capture.

## 0.3.6

**A repeat push of a policy change reads the base scan from the store.** When the head changes the
policy or the engine, `compare` evaluates the base code under the head's engine and policy. That
scan is now stored, keyed by the base tree's inputs, the head's engine, policy and framework, so the
next push of the same branch reads it and checks out nothing. On the PostHog monorepo a second push
of a policy change fell from about 34 s to under 2 s of CPU on a server; the first push costs the
same as before. The stored scan reads no ledger and no exceptions, so it never stands in for a
`check` of the same tree.

**The edge rules share one pass.** Every judged edge rule, and every coverage rule's edge covers,
read each edge once: its source, destinations and environment. Each rule then runs its own decision
on that read, in the same order and with the same rows as before. On the PostHog monorepo the rule
loop of a warm `check --index --lines` fell from about 8.6 s to 6.0 s of CPU, with about the same
peak memory.

**The link's `sequences` step reads each file once.** One memo per file serves both the file's own
pass and the bindings it follows, for about 0.75 s less CPU on the PostHog monorepo.

**A kept binding answer records its read for every reader.** A reader that got a cached
`bound_name` answer recorded no read, so an edit to that binding could leave a stored result in
place that depended on it.

## 0.3.5

**`compare --head <rev>` judges a commit, not the working tree.** The code, the policy, the merge
base and the renames come from the commit, so unstaged and untracked files no longer change the
verdict. Without `--head`, `compare` reads the working tree as before. A pre-push hook runs
`hoglint compare --base <merge base> --head <pushed sha>`.

**`compare` reuses what `check` stored.** Every stored summary now lists its group edges, so a
`compare` right after a `check` of the same tree reads the head, and the base when it is stored,
from the store, and checks out the base only when it reads the base's code. On the PostHog
monorepo a push right after a commit fell from about 64 s to about 1 s of CPU on a server.
Summaries grow by about 4 %.

**The hook leaves removal records to `compare`.** `check --index --lines` no longer checks owed
removal records, so a rule with `removals = true` no longer runs HEAD's whole tree first, and the
first commit after a pull takes about 45 % less CPU on the PostHog monorepo. `check` without
`--lines`, `check --write-ledger` and `compare` still check them.

**A line that growth admits reads the same in both parts of `compare`.** Its head check reports
the line as moved, as `check` does: it asks for `--write-ledger`, not a fix.

**The hook starts fewer git processes.** One `git cat-file --batch` serves every blob a run reads,
each git answer is kept once per run, and reads that need nothing of the run start in threads: 12
git processes instead of 18. A `cat-file` that dies mid-blob fails the read instead of handing
back a cut-off file.

**A run whose producer failed is never stored.** A producer that failed once, for a reason outside
the cache key, used to store its result as a healthy run, and the next commit read it as HEAD's
baseline and could block on a wrong "introduced". `summary import` skips such a summary, and
`compare` then scans the base itself.

**Git failures end the run instead of reading as absent.** A ledger or exceptions file git cannot
read, or a commit it cannot resolve, now exits 3 with git's message. Only a missing path or commit
reads as absent.

**A failed pack makes the rules that read its edges incomplete.** Packs declare the kinds they
refine, so a whole-pack failure no longer leaves those rules judging a graph without the pack's
facts.

**A config error that staged code causes blocks the commit.** Under `--lines`, a config error that
HEAD does not have, such as a staged class that matches two kinds, blocks with its own headline
instead of letting the commit through.

**Labels, label globs and selectors are written once, in Rust.** The Python labeler, its selector
evaluation and its label glob dialect are gone. Owners at report time, `explain` sources, entity
selection, levels and watched covers read from the engine, with the same output. An owner field
declared on symbols shows no owners instead of an error, and a coverage rule whose identity reads a
provider field no longer fails.

**The engine words a Django uses failure itself.** The Python copy of the Django use shapes is
gone. A file the engine cannot read gives the same failure text; only malformed derived JSON, which
the extractor never writes, now carries serde's wording.

**Adapter globs turn paths away by their literal ends first.** A glob such as
`**/**/**/**/generated.py` over deep paths took seconds and now takes milliseconds.

**The first run after upgrading extracts facts again.** The facts id changed once, because the
flag names now live next to the flags in the engine.

**`bin/parity` and the PostHog pack's facade facts producer are gone.** The tool compared Hoglint
with tach, import-linter, the product lint and Django's invariant test, and PostHog has none of
their configs any more, so it could not run against a current tree. The facade facts producer
(`hoglint.packs.posthog.facade`) and the legacy ledger script that alone ran it went with it: core
computes the same surfaces in Rust. No config key or output of `check` changes.

**`check --index --lines` blocks a staged ledger shrink for debt the staged code still has.**
`hoglint ledger shrink` reads the working tree, not the index, so with `git add -p` a commit could
stage the shrunk ledger, leave the code fix unstaged, and pass the hook with only a count for CI.
Such a commit now stops with a `ledger-dropped` problem that names the cause and the two fixes:
stage the code fix too, or unstage the ledger change.

**The hook says when a commit adds an exception that allows a finding.** A new or widened entry in
`hoglint.exceptions.toml` that allows a finding gets one line under `check --index --lines`. It
does not block: the owners of the exceptions file review it in CI. The line tells an agent not to
add exceptions to silence a finding.

**`--json-out <path>` writes the JSON report next to the text.** `check` and `compare` print their
text as usual and write the object that `--json` prints to the file, from the same run and with the
same exit code, whatever the verdict. The file is UTF-8. A file that cannot be written costs one
line on stderr and never changes the exit code. When Hoglint could not run at all, the file holds a `could-not-run`
problem. `--json` and `--json-out` together are refused. Under `--lines`, the JSON also counts what
blocks, the new findings per rule on and off the staged lines, the ledger lines and exceptions the
commit stages, and the exceptions it adds that allow a finding (additive, format 1).

**`hoglint watched` names the files a run analyzes.** The new key `covers` lists gitignore-style
patterns, read in order: the includes (`**/*.py`, `**/*.pyi`), then each exclusion with `!`
(hidden paths, everything under a directory named like a source file, such as `generated.py/`,
and each `[discovery] exclude`). A reader can tell a file Hoglint never reads from a file no group
watches. A source file under such a directory is listed as not covered, on purpose: it only widens
what a reader selects. The format stays 2.

**The hook's words match each case.** A block with no finding says "1 problem", not "1 other
problem", and the guard says not to hand-edit the ledger, since a fix can be a Hoglint command. A
staged config error is framed like every other block, with what to do. A staged file Hoglint cannot
read, such as a link that leads nowhere, says the fault is in the file (it still exits 2). The line
that counts what CI judges names `hoglint check --write-ledger` when everything moved with a
rename, and says when the commit may have caused a finding off its staged lines. Debt the commit
records itself is no longer called existing debt, and the cut debt list names the command that
lists every row. `ledger shrink` says "1 line", not "1 lines".

**A class's kind reads through third-party bases everywhere the rules read it.** The rules follow
a class's lineage through the third-party classes whose sources the run reads (`[discovery]
external`), but the steps Python runs stopped at the first third-party class. For such a class,
`explain` could show a `kind` and symbol labels the verdicts did not use, a layout rule's
`registry` check reported a member that subclasses the registry's base through a third-party class,
and a class that two kinds hold only through third-party bases stopped the run with an internal
error instead of reporting the kind conflict. They now read the same lineage as the rules. Classes
whose lineage stays in the repo, and packages the run does not read, are unchanged.

## 0.3.4

**`check --json` and `compare --json` print the report as one JSON object.** CI can read
Hoglint's verdict, findings, unknowns, problems and compare's sections without parsing the text.
The object holds every row, none cut, whatever the text view would show; the exit code is the same.
It works with `check --index` and `check --index --lines`, and a config error prints an object
too. The contract is versioned (`"format": 1`, apart from the `watched` format), its keys are
stable and sorted, and `hoglint help json` describes them. `--json` takes none of `--rule`,
`--write-ledger` and `--changed`.

**A hook can name a model by its label.** A `[django] hooks` table takes `app_label` and
`model_name`, the arguments that name a model by Django app label and model name, by keyword and
position as `callables` does (`app_label = ["app_label", 1], model_name = ["model_name", 2]`). A
call with two string literals there registers that model into the hook's module, as a model class
argument does since 0.3.0, so the crossing rules judge it. A call whose label Hoglint cannot read
is an unresolved edge, so the call is incomplete. Hooks without the keys are unchanged.

**`check --index --lines` scopes the hook to the commit's staged lines.** A hook can call
`hoglint check --index --lines` and read its exit code, with no filter of its own. A new finding
blocks only when one of its places sits on a line the commit adds or edits, or in a new file; debt
in a file that only moved does not block. A stale ledger line blocks when the commit caused it (run
`hoglint ledger shrink`, then stage the ledger). A config error blocks when the commit stages the
config; one it does not stage exits 3, so the commit continues and CI judges it. Everything else is
counted in one line for CI. Advisory rows on staged lines get one line each, and ledger debt on
changed lines is listed (at most 10 rows) without blocking. The exit codes are unchanged; see
`hoglint help hook`.

## 0.3.3

**`compare` passes growth the change's own policy change allows, for review.** A change that adds
code a rule would flag and, in the same change, a policy line that takes it out (such as a dev
command added to the preset's test code `[[assign]]`) failed as code growth, since growth was judged
only under the base policy. Such growth now passes under "code growth the change's own policy change
allows (needs a person's review)" when the head scan no longer holds it and the engine is the same
on both sides; the code owners of the policy files review it. Growth any head policy still finds,
and growth in a change that also moves the engine pin, still fails.

## 0.3.2

**A test's patch target is judged again.** In the PostHog preset, `public-surface`, `facade-bypass`
and `core-internals` now judge a `patch("...")` target in a test like an import, so a test that
patches another product's internals is a finding; patch through the product's facade instead. A
patch of a module in the test's own package stays clean. Constants, test data and `import_module`
strings in tests are still not judged. Write the ledger once after the upgrade
(`hoglint check --write-ledger --record-growth`) to record the existing patch targets as debt.

**`compare` fails when it cannot scan a base that pins an engine.** A source checkout inside the
repo that finds no engine in the base, while the base pins one, now exits 2 ("base scan failed")
with the reason and the remedy: run an installed engine outside the repo, as CI does, or pass
`--base-engine current`. Before, it warned and could pass where CI blocks. A base that pins no
engine (it predates hoglint) still passes with a note.

**A move no longer admits a new package cycle.** A package cycle row that the base did not report
is now code growth, also when a move made it out of edges that existed before. Before, moving core
code into a product could turn core edges into a cycle between two products, and `compare` passed it
under "admitted moves (review)". It now fails under "code growth (fails)". Renaming a whole product
that sits on a cycle the base already reported is still an admitted move. Only rules with the
`cycle` primitive change; move admission of every other rule is as before. `compare` takes this from
the engine that scans the base, so it applies once the base commit pins this version.

**Move admission judges each witness by its own edge.** A reach or cycle row names up to three
edges as witnesses. With an `edge.*` column such as `edge.kind` in the rule's identity, every
witness was looked up under the first edge's values, so a witness of another kind matched no counted
coupling and passed as old: a new edge that came with a move could land under "admitted moves
(review)". Each witness now carries its own edge's values, and such growth fails under "code growth
(fails)". A rule whose primitive judges no single edge, such as `export` with `edge.label` in its
identity, admits no move, as documented; before, its rows on a renamed module passed the same way.
When the scan of the head names a witness it did not count, `compare` reports a failed base scan and
exits 2 instead of admitting the row. `compare` takes the witnesses from the engine that scans the
base, so a base that pins an older version can hit that exit 2 on such rows until the pin moves.

**`compare` scans the base with the pinned engine from a virtual environment inside the checkout.**
An installed hoglint in a venv inside the repo (PostHog's dev environment puts one under `.flox/`)
counted as an engine inside the repo. `compare` then looked for that package in the base commit,
did not find it, and skipped the base scan as if the base predated hoglint. Without a base scan the
growth check is skipped and no unknown counts as exposed, so a local `compare` could pass where CI
blocks. An installed engine now always runs the version the base pins, as in CI. When `compare`
still runs without a base scan, it says so on the line under the verdict and on stderr: a short
note when the base predates hoglint, and a warning with the cause and the remedy when the base pins
an engine that this run could not find (that warning is now a failure, see above).

**Django's default settings resolve.** A setting that no settings module binds now reads Django's
default, because third-party files now carry `binds` facts. So `import_string(settings.X)` of
such a setting is an edge to what the default names, not an unknown. The fact cache extracts
third-party files again once.

**The native module moves to patched pyo3 and SQLite.** `hoglint_native` now builds with pyo3
0.29.0, which fixes an out-of-bounds read in list and tuple iterators (RUSTSEC-2026-0176) and a
missing `Sync` bound on closures (RUSTSEC-2026-0177). Its bundled SQLite comes from rusqlite 0.41
and is now 3.54.1, which fixes a read of uninitialized memory through a mismatched `-wal` file
(RUSTSEC-2026-0459). The fact store and its stored rows do not change.

## 0.3.1

**`[locks]` is gone; the locks are rules and ledger records.** A config that still has `[locks]`
fails and says what replaced it. Lock A is the PostHog preset's rule `facade-bypass` and lock D is
`core-internals`; both block, with their existing debt in the ledger, so a new coupling is ordinary
growth. Locks B and C are now `removals = true` on a rule with `ledger = false`, which PostHog's
`public-surface` uses. The hook, `check` and `compare` print no lock sections any more: a blocked
coupling is a finding of its rule, and removal records and clean packages get their own sections. A
change that loosens policy is not judged under the base policy: the code-owner review of the
policy files is that gate. A base commit whose config still has `[locks]` is read without it, so
`compare` against a 0.3.0 base works. Write the ledger once after the upgrade
(`hoglint check --write-ledger --record-growth`) to record the debt of the blocking rules.

**Facts live in the root config; a preset holds policy only.** The config check now refuses a
section in the wrong file. `[discovery]`, a pack's section such as `[django]`, `[registries]`,
`[providers]`, `[ledger]`, `[engine]` and `[outputs]` say what the repo is and must sit in the root
`hoglint.toml`; in a preset or a pack's file they are a config error that names the section and the
file. To fix it, move each such section from the preset into the root config. Where the root
config patched a list the preset set (`reference_names = { add = [...] }`), write the whole list
there instead. A base commit's config is still read as it was.

**One home per policy key.** A rule, field, zone, level, condition or other policy key defined in
both the root config and a preset of the repo, or in two presets, is a config error, also with
`replace = true` or a list patch. A whole-table `replace = true` (in `[roles]` or `[conditions]`)
that would drop a key another file of the repo sets is the same error. Keep one definition.
`replace = true` and list patches still override what a pack ships. `[[assign]]` entries and
`[vocabulary]` lists still merge from every file.

**Removal records key on the coupling.** A record is now `removed:<rule> <package> <object>`: the
source package and the object the code resolves to, so an alias, a re-export, a dotted path or an
import of the object's module brings no removed coupling back unseen. A record that a change adds
while the code still uses its coupling fails. The base ledger is read where the base config puts
it. An exception of a rule with removal records must name every identity column. Records written
by 0.3.0 are not read.

**`facade-bypass`.** A use of an object that its own package's export hands to the source, named
through any other module (the package's internals, a core re-export, another product's facade),
is a finding, judged at the object's origin. The message names the export to import from. Every
new bypass counts as growth, so removing one does not pay for another. Adding an export makes the
old imports of that object findings; growth lets those through for review when the change does
not touch their files. A dotted path in a test is not judged. A cross-package import that resolves
to nothing is a finding here too, next to its `public-surface` or `core-internals` row.

**`core-internals` blocks.** Core naming a product object that the product's export does not hand
to it is now a blocking, ledgered finding, core tests included. A dotted path in a test (a patch
target, a constant that holds one, a test's data) stays out; a test's imports and references
count. A test's coupling no longer pays for a new one in production code. An object the export
does hand out belongs to `facade-bypass`.

**`unjudged-imports`.** The PostHog preset's new rule, blocking and ledgered: code outside
migrations and not labelled history may not import a migration module, a module labelled history,
or a file that `[discovery] exclude` holds. No rule judges what those modules import, so a helper
there could hand any product's internals to the code that imports it. Migrations and history may
import each other. Tests are judged, except a dotted path in a test. An unresolved import is an
unknown row. The fix is to move the shared code into a module the rules judge and import it from
there.

**`offered` rule key.** An entrypoint rule with `offered = true` keeps only the rows whose object
an export of the object's own package hands to the source; `offered = false` keeps only the
others. A row whose import resolves to nothing stays on both sides, for `on_unresolved` to judge.
An export now offers objects its package owns outside its directory too. `[roles] group` must name
a module field; a symbol field is a config error. `explain edge:` prints each row's offer.

**`excluded` and `module_context` endpoint fields.** A rule can now ask where an import lands in
terms of what the rules skip. `excluded` is true when `[discovery] exclude` holds the module's
file; names still resolve through such a file and no edge starts there. `module_context` is where
the module's own code runs (`test`, `migration` or `prod`, with `type_only` for a stub), from its
path and `[discovery] tests` and `migrations`; `context` stays the edge's. No built-in rule reads
them, so a config that excludes files needs a rule such as `unjudged-imports` to judge imports
into them.

**Imports are read past what they name, for every rule.** Some import forms reached first-party
code with no edge, so no rule saw them. Each is now an edge of an existing kind, with no rule or
config change. An attribute chain through a module alias that reaches a submodule of a parent
package, or a name the module re-exports, is a `reference` edge; a literal
`getattr(alias, "name")` reads as `alias.name`. `importlib.import_module("m").f` and
`getattr(importlib.import_module("m"), "f")` are a `dotted-path` edge to `m.f`, also through an
aliased loader. A star import of a first-party module is one `import` edge per name it binds, in
every module; a source whose names cannot be read is one unresolved edge to `<source>.*`. The
Django pack follows `import_string(settings.X)` and `importlib.import_module(settings.X)` to the
string the settings modules bind `X` to, when they bind it exactly once to one literal (or to
Django's default when none binds it); any other setting is an unresolved `dotted-path` edge. Expect
more rows and unknowns after the upgrade: the code was already there, the reader now sees it. The
new fact kind `binds` counts the bindings of each module-level name, so the fact cache extracts
every file again on the first run.

**Evidence stamp.** `hoglint watched` adds `head` (the checkout's `git rev-parse HEAD`), `dirty` (a
tracked scanned file differs from `head`, staged or not; untracked files never count) and `inputs`
(a sha256 digest of the bytes of every scanned file and the policy), so a consumer can tell which
checkout a document came from and whether the tree has moved. Without git, `head` and `dirty` are
null. A scanned file that cannot be read makes `inputs` null, is named in `problems` and sets
`complete` to false. The format stays 2.

**Summary protocol 8.** The stored summary drops the lock rows and keeps what removal records and
clean packages read. The reader still reads protocols 6 and 7.

## 0.3.0

**Locks on crossings.** A new `[locks]` config section turns four ratchets on the crossings rules
into blocking checks. Lock A: a new use may not bypass an export that already hands out the same
object. Lock B: a package with no crossing at the base may not gain its first. Lock C: a crossing
that went away stays away. Lock D: core takes no new product internal. `[locks]` names the
crossings rules (`crossings`), the rules that get export offers (`bypass`) and the core tier
(`core`). `check`, `check --write-ledger`, the pre-commit hook and `compare` share one evaluator, so
the hook writes what CI expects. The locks judge couplings, not statements: one more import or
mention of a name a module already uses passes. The fix for a blocked crossing is the author's, at
most a facade function of the target added in the same change.

**Removal records.** When a key of a ledger-free crossings rule goes to zero, `check --write-ledger`
adds a `removed:<rule>` line to the ledger. Lock C reads the records of the base ledger, so dropping
a record and restoring the crossing in one change still fails. No tool drops a record; a needed
comeback is a reviewed exception. Lock C blocks only a real comeback: a recorded key with no row at
the base and rows at the head. `check --base <ref>` judges against a merge base, and with
`--write-ledger` it adds a record a commit left out.

**Lock D judges at the origin.** Lock D reads only crossings rules that place a use at the object's
origin, whatever module the code imported it through. Moving a core import from a core re-export to
the product's own path takes nothing new, and a new use through a core re-export is a new coupling.
The PostHog preset adds the advisory rule `core-internals` for this. The config check fails a
`[locks] core` with no such rule. An exception now allows a coupling in every crossings rule with
the same identity columns, so a core import needs one exception, not one per rule.

**New crossings by target.** `compare` lists each new crossing that no lock blocks under its target
package, with the target module's owners, so the owning team sees what reached into it without a
review request.

**Export offers.** Rows of the rules in `[locks] bypass`, and of the crossings rules that judge a
name, carry the export that already hands the row's object to its source. An import of a whole
module is offered what an export offers of that module's names. Use-shape rules get no offers, so
exporting a model is still no fix for a query on it. Rules outside the list pay nothing.

**Registered models are crossings.** A model class that a product hands to a declared hook (for
example `register_model("Action", Action)` in an AppConfig's `ready()`) now makes a `reference` edge
with the shape `registered`, from the hook's module to the model, at the caller's line. The crossings
rules judge it like an import of the model by the hook's module. No new config key: the
`[django] hooks` list already names the registration points. The product starts a registration, so
the PostHog preset keeps the `registered` shape out of `core-internals` and lock D does not judge
it.

**Celery autodiscovery.** The Django pack reads `app.autodiscover_tasks()` as a `loads` edge to each
installed app's `tasks` module (or its `related_name`), and the module-level imports of a loaded task
module get `autodiscovered = "tasks"`. Shapes Hoglint cannot name fail the `loads` producer, so
`hoglint watched` answers incomplete instead of leaving a task module out: a package list, a
`related_name` that is no literal or is dotted, the method reached through an alias, `getattr` or
`functools.partial`, and an AppConfig whose `name` is not one plain constant in the class body. The
new fact kind `mentions` (option `watch_mentions`) records each place a watched name stands anywhere
but as a call's callee. An f-string with no fields counts as a string literal there.

**Lazy exports through `__getattr__`.** A module `__getattr__` (PEP 562) that compares its parameter
with a string literal and imports that name from a module now hands the name out like an entry of a
lazy-import dict. Any other body shape still hands out nothing.

**`hoglint watched` format 2.** Each group now carries its closure: the watched set grown by what
code outside the product runs (files imported from outside, their imports inside the product,
package `__init__.py` files, symlink hops). The output also holds the group graph, product to the
products it imports. There a file's group is the zone root it sits under, not its group label, and
the graph holds every group a zone root names, also the ones the level leaves out. Readers of
format 1 must move to format 2.

**New unowned unknowns block.** An unknown of a rule the Isolated level requires, whose subjects sit
only in core or in no selected group, failed nothing before. It now counts as `unowned`: `check` and
`compare` block a new one and list an old one as inherited. It still fails no group's level and
leaves the `watched` answer complete.

**Summary protocol 7.** The stored scan summary keeps every row of the crossings rules and every
module by package, which the locks need from a base scan. The reader still reads protocol 6, which
has no lock rows; `compare` then judges both sides under the head engine and policy, as a pin bump
from 0.2.x needs. `compare --base-engine current` (or `HOGLINT_BASE_ENGINE=current`) scans the base
with the running engine instead of the pinned one.

**Class-private imports.** Inside a class, an import bound as `__x` and read as `_Class__x`, or the
other way round, now gets its reference edge. Both spellings compile to the same name.

**Known limits.** Some changes read as a new coupling by design: a symbol moved between modules
inside the target product, a move into a product, an edge kind changed to a safer one, and a
definition moved from core into a product that an unchanged core file still uses. Two changes that
each remove one of the last two uses of a key each see two go to one, so only a check on the merge
result catches the missing removal record. A registration that names the model through the
product's own facade still makes a `model-crossings` row that lock D reads.

## 0.2.7

**Imports read by Python's scoping.** A name is an import use only where an import binds it in the
nearest enclosing scope. A function that assigns `BATCH_SIZE = 500` or takes a `config` parameter no
longer gets reference edges to an import another function makes, so those false edges and the
"cannot place" unknowns they caused are gone. Reads that Python may still resolve to the import stay:
a class body, a star import, and any name with `__`, which class mangling may respell.

## 0.2.6

**Damaged fact store entries are a miss.** Store bodies and record frames carry a checksum, and a
body that fails it, or does not decode, is extracted again instead of failing the run or giving
other facts. A stored item count larger than the bytes left is refused instead of asking for a huge
allocation. The store layout moves to 6, so the first run builds a new database file.

**Exposed unknowns in compare.** An unknown that a policy or engine change makes visible in code the
change never touched gets its own "exposed" section, naming the change, instead of reading as
introduced by the author.

**Client `.connect()` calls.** A `.connect()` with no receiver argument is no signal connect, so a
database or API client call in a file that imports some `dispatch` module no longer makes an
unknown.

## 0.2.5

**Lost levels need a person.** `ledger shrink` and `check --write-ledger` keep a `level:` line whose
group no longer passes the level, list it, and say what a person decides. `--drop-levels` lets the
group lose the level. The hook words a stale level line as "needs a person" instead of a safe fix.

**Cycle findings name the way back.** A cycle finding ends with the shortest existing path from the
destination back to the source, with the place of each step's first witness.

**Undeclared registries.** A call of a declared registry loader with a name no `[registries.*]`
entry declares is an incomplete item (`config:undeclared-registry`), and the run exits 2.

**Dynamic signal connects.** A `.connect` on an expression or an unresolved name, in a file that
imports a `signals` or `dispatch` module, is an unknown instead of no edge.

**Written limits, by site.** `hoglint watched` reports each place where a written limit applies
(limits 9 to 12), so no limit is silent. A decorated registered item reads as itself only when its
decorators are declared in `[discovery] registering_decorators` and `wrapper_decorators` (limit 12).
`sys.modules.get("<literal>")` reads as the module it names.

## 0.2.4

**A stricter `hoglint watched`.** Adversarial rounds found shapes where core runs a product file that
the watched set did not list. The reading now follows aliases and rebinding, every binding form of a
registered name, computed imports over a list of paths, and stores into a module or class from any
file. A registered name it cannot read is an unread item of its product, so the answer is
incomplete, never silently too small. Visible changes to the import system (`sys.meta_path`,
`sys.path_hooks`, a package's `__path__`, a replaced `__import__`, `importlib.invalidate_caches()`)
fail closed. `sys.modules` removals and restores and search-path redirection are written limits 10
and 11.

**Facade that re-exports an import to itself.** The export check no longer loops forever on it.

## 0.2.3

**Faster warm checks.** Django `installs` items stay stored, so a warm check reuses them instead of
running them again. App setup and admin imports are read by file, task input globs match with one
regex, and coverage locations find their module files by bisect.

**Instance-named hooks.** Each stored `installs` item checks again whether a hook named on an
instance still applies.

## 0.2.2

**Registry declarations.** A `[registries.<name>]` entry can name a declaration attribute, a value
in which a product declares what core registers (for example its Temporal workflows and
activities). `hoglint watched` reads what that value registers, so the files stay watched when a
product moves to a declaration.

**Modules that build a registered list.** The items cover now also watches the module that builds a
registered list from items of other modules, since it decides what core registers too.

**Computed imports in registry modules.** The PostHog preset's `dynamic-imports` exempts only the
declared registry loaders (new endpoint field `registry_loader`), so a computed import elsewhere in a
registry module stays unknown.

## 0.2.1

**compare with an older pinned base.** The pinned base engine is installed without its dependencies
under the cache root and runs under the head's interpreter, so both scans read the same third-party
sources. A base scan with a producer failure the head does not have makes `compare` exit 2, instead
of reporting every head unknown as new.

## 0.2.0

**`hoglint watched`.** Prints, per group of the level, the claim, the verdict, its reasons and the
watched files, as one JSON object (format 1). `complete` is false when an unknown can make a set too
small. `compare` lists files a group stops watching.

**`query --by package` and `--json`.** Groups query rows by the package of the source module, and
prints one stable JSON object. Rows of advisory rules get the status `advisory`, not `new`.

**Django hooks hand on callables.** A `[django] hooks` entry may be `{ name, callables }` naming the
arguments that hand the hook a callable, and the hook call's `installs` edge records them. A save
on a model instance reads as an instance write.

**Items of registered lists.** A coverage cover with the `items` endpoint needs the module that
defines each item of a module-level list, through nested lists. An item it cannot read is unknown.

**PostHog preset.** New rule `facade-no-state` (a facade changes no state), replacing
`atomic-outside-views`, and declared front doors for the egress and ingress packages.

## 0.1.0

First release.
