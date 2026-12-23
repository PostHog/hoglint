# hoglint: notes for agents and engineers

Hoglint is a boundary linter for large Python and Django monorepos, built at PostHog.
It extracts facts from every Python file, links them into one graph of couplings, and judges that graph against rules written in TOML, with existing debt carried in a generated ledger.
A Rust engine does the per-row work behind a thin Python shell (PyO3); it alone builds the graph.

## Where to read

Find your question here first; each answer points at the one place that holds it.

- **What a word means:** `docs/design/glossary.md`, each word with the config key or module where it lives.
- **Whether an idea was already weighed:** `docs/design/traps.md`, then the "Considered and rejected" section of its topic page.
- **What is true today in one area:** the "As it stands" block of its page in `docs/design/` (the table in `docs/design/README.md` names the pages).
- **Why something was decided:** the decision by its D-number in `docs/history/`: `decision-log.md` (D1 to D21), `decision-log-2.md` (D22 to D47) and `decision-log-3.md` (D48 to D70, then D100, D127 to D144, from D150). The numbers between are not published.
- **The study behind a decision:** `docs/research/README.md`.
- **Which verdict a kind of code gets:** `tests/model_repo/CASES.md`, one case per row, with a finding and a clean neighbor.
- **Where code lives:** the extractor in `src/*.rs` (`src/walker.rs` walks a file), the link and the rule judgment in `src/link/`, Rust pack parts in `src/link/packs/<name>/`, the PyO3 binding in `binding/`, the Python shell in `hoglint/`, Python packs in `hoglint/packs/<name>/`.
- **Whether code belongs in core, a pack or the preset:** principle 4 below, then "The pack API" in `docs/design/05-engine.md`.
- **Whether to add a flag, a config key, a command or a rule kind:** the last working rule below: name the caller that acts on its answer and the decision it replaces, or do not add it.
- **Whether a change may move rows, and how to show it:** principle 5 and "How a change is verified" below.
- **How work is gated and reviewed:** `docs/design/12-how-work-is-done.md`.
- **What a user reads:** `hoglint help <topic>`, from `hoglint/pages/`.
- **A release:** "Releasing" below.

**Before you propose a design change:** read `docs/design/<topic>.md` and `docs/design/traps.md`.
Most ideas that look obviously right were already weighed.
In the proposal, say what was decided before and why, and what changed since (a new measurement, a changed condition, a new decision by the owner).

**When something is decided:** add it to the topic page (Decided, Why, Considered and rejected) and append an entry to the newest decision log file, with the next D-number, the date, and who decided.

## Fixed principles

These hold for every change.
A change that breaks one is a design change for the owner, not a refactor.
They all serve one root: Hoglint carries the safety of PostHog's Isolated test skip, where a product skips other products' suites only when no coupling is missed.

`docs/design/01-purpose-and-principles.md` holds the same list with the same numbers, and why each holds; cite a principle by its number.
Each one says how it is checked:
`[test: …]` and `[model repo]` fail a pytest run, `[bin/prove: …]` fails a check of `bin/prove`, and `[review]` is checked by nothing but you and the reviewer.
A principle marked `[review]`, or a part of one, is the one to reread before you ask for a review.

1. **Nothing deletes an edge.**
   Ledger lines and exceptions decide whether a finding blocks; they never remove an edge from reach, cycle or impact views.
   Checked by: `[review]`.
2. **Unknown is never clean.**
   A parse failure, an unresolved name, an unsupported form or an exhausted budget is a stored obligation.
   An incomplete run exits 2, never 0.
   A column, key or file the engine cannot read is an error, not an empty answer.
   Checked by: `[model repo]` for the forms it has a case for (the cases in `tests/model_repo/CASES.md` whose reason says "unknown is never clean", in either case) and `[test: tests/rules/test_attribution.py]` for unreadable git inputs; `[review]` for a new form, which needs its own case.
3. **A cache problem is never a wrong answer and never a failed run.**
   It may only cost time.
   Keys come from the bytes actually read; a miss is never an error; a corrupt store is moved aside.
   Checked by: `[test: tests/native/test_factdb.py, tests/rules/test_answers.py]` for the stores there; `[bin/prove: store modes (model repository)]` against a cold dump; `[review]` for a new store.
4. **Core holds no framework or company name.**
   Django lives in the Django pack, PostHog in its pack and preset.
   A pack is a directory of `hoglint/packs/` with its `pack.toml`, loaded only by a config's `extends = ["hoglint:<name>"]`; the rest of `hoglint/` imports no pack.
   A pack's Rust part lives under `src/link/packs/<name>/` with its binding entry; the crate outside `src/link/packs/` names no framework.
   A pack written in Python needs no crate change; a Rust pack needs a crate change and a wheel release.
   The engine's word for a public surface is `export`, not "facade".
   Checked by: `[test: tests/core/test_packs.py]`: core imports no pack, the crate outside `src/link/packs/` uses no Rust pack, and no core file names PostHog, Django, Celery, Temporal or "facade", in code, comments, test data inside `hoglint/` and `src/`, or shipped pages; `[review]` for any other framework name and for a framework's API names (`shared_task`, `get_model`), which the word list cannot see.
5. **One engine; a change moves no row it does not name.**
   The native engine builds the graph and judges every rule; Python words its rows and holds the rule metadata and the steps with no Rust twin.
   A rule, label or selector change is written once, in Rust: rule judgment, edge values, module and symbol labels, entity-selector evaluation and the label glob dialect.
   Python asks Rust for every label answer and words it: `explain`'s sources, conflict messages, owners at report time and entity selection.
   A change to rows or words is a named delta against the model repository's stored rows, tables and messages, the stored rule runs (`tests/native/stored_rows.json`, and one generated config per rule mode in `generated_runs.jsonl`), the stored sample of `explain` (`tests/model_repo/explained.txt`), the slot table test and the real-size compare with a base.
   Checked by: `[model repo]` and `[test: tests/native/test_evaluator.py]` (the stored runs) for rows and words; `[bin/prove: --real <snapshot> --base <rev>]` at real size; `[review]` for "written once, in Rust".
6. **Every run is exact.**
   Any reuse of a stored answer must equal a full run, and an oracle must prove it.
   The one exception is the commit hook's quick check (D267): it defers the rules it cannot judge from the commit's files to the push, and evidence from a stale index entry warns and never blocks.
   It may miss a block, which the push catches; a block the full check would not give is a bug (D60).
   The push (`compare`) and CI stay exact.
   The owner accepted this on Dec 19: "'the agent learns about those findings only at push' this is totally fine, if we speed up things in turn", and of the stored index, "even with the danger it's outdated or imprecise".
   Checked by: `[bin/prove: determinism (model repository), store modes (model repository)]`; `[test: tests/focused/test_focused.py]` that the quick check blocks as the full check does on the rules it serves; `[review]` that a new reuse brings its own oracle, and that nothing but the commit hook's quick check defers a rule or lets stale evidence warn.
7. **The seam rule: a functional core in an imperative shell.**
   Python hands Rust the config and the snapshot once and gets back rows it prints.
   A call per row, or an object per row that nobody prints, is the defect to look for.
   A call per printed item on the few items a report shows, such as owners at report time (`PathLabels`, one module at a time), is the allowed form; a call per graph row is not.
   Judging is a pure function of the snapshot, the config and the facts: the link and the rules, ledger growth and moves (`compare.py`), hook line attribution (`lines.py`), the watched sets and closures, and entity selectors read no file, run no process, read no environment or clock and print nothing.
   The shell (`cli.py`, `hook.py`, the stores) reads git, files and the clock before, and writes and prints after; a date decides only at report time, from stored review dates.
   The known exception is the providers: the shell opens them through `RuleInputs.capture` (D40) before judgment, and they run their own code against the installed environment, so purity does not hold for them (`docs/research/engine-prior-art.md` lists the environment and the owners files among the inputs that bypass the snapshot).
   Checked by: `[test: tests/core/test_pure_core.py]` for the judging modules and the link (its trace file and stage timers excepted); `[review]` for a module that starts to judge and is not in the test's list, and for the per-row seam.

## Build, test, lint

The Rust toolchain is pinned in `rust-toolchain.toml`; `bin/build` asks rustup for it.
Python tools come from the repo's own virtual environment at `.venv`, set up from the `dev` dependency group in `pyproject.toml`.
Call them by path, so no other environment is used by accident.

```sh
export CARGO_TARGET_DIR=<a target directory of your own>   # not a shared default
export XDG_CACHE_HOME=<a private cache directory>            # never your real hoglint cache
bin/build                                   # the extractor and the native module; rerun after any change under src/ or binding/
HOGLINT_REQUIRE_NATIVE=1 .venv/bin/python -m pytest -q   # a missing native module fails, never skips
cargo test                                  # the root package
cargo clippy --workspace --all-targets -- -D warnings
cargo fmt --all --check
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/ty check --output-format concise  # zero diagnostics
bin/prove                                   # all of the above side by side, plus the model repository, determinism and store modes
```

- `bin/prove` builds first, runs every check above with a private copy of the native module and a private cache per check, and prints one line per check, with a log file each.
  With `--real <snapshot> --base <rev>` it also compares the head with the base row by row at real size; `--replay <sample>` adds the replay sample.
  `bin/prove --help` names the options and the environment variables for real-size runs.
- One wheel named `hoglint` ships the package, the native module and the `hoglint-facts` binary.
  `bin/stage-facts` stages the binary, then `maturin build --release --locked` builds the wheel; `bin/build` does both and leaves the wheel in `$CARGO_TARGET_DIR/wheels`.
  `.github/workflows/ci.yml` runs the checks above on each pull request; `.github/workflows/wheels.yml` builds the release wheels and publishes them on a `v*` tag only.
- `cargo test --workspace` cannot link the binding's test binary; test the root package.
- `clippy` needs `--workspace`, or it never lints the binding crate.
- Both crates take their lints from `[workspace.lints]` in the root `Cargo.toml`: clippy `pedantic` with a few named allows, plus restriction lints.
  A lint exception in code is an `#[expect]` with a `reason`.
- `rustfmt.toml` pins `style_edition = "2024"`, so an editor's bare `rustfmt` formats like `cargo fmt`.
- `deny.toml` holds the `cargo deny check` policy CI runs: advisories, a license allowlist, duplicate versions (a warning) and crates.io as the only source.
- The PostHog owners provider imports a package that only the PostHog monorepo has, so two of its tests fail in this repo's environment.
  Add no other failure.
- Parity dumps and build directories are large.
  Delete them after a compare, and keep each run's cache root private.

## Releasing

- A release is one commit, `chore(release): set the version to <version>`, that sets the version in `pyproject.toml`, `binding/Cargo.toml`, `Cargo.lock` and `uv.lock`, and adds a `## <version>` section on top of `CHANGELOG.md`.
- The section has one entry per change a user notices: a bold lead line, then a short plain paragraph on what changed for them, why, and any config key, flag or format they must act on.
  Write it from the commits since the last tag; leave out internal ids, dates and refactors.
- The owner pushes the tag `v<version>` on that commit.
  Its publish job waits until the owner approves it in Slack, in `#approvals-devex`.
  `.github/workflows/wheels.yml` then publishes the wheels to PyPI and creates the GitHub release with that section as its notes (`bin/release-notes <version>` prints them).
  A tag whose version has no section stops before anything is published.

## How a change is verified

- **Zero delta against the base.**
  Run `bin/prove`, and `bin/prove --real <snapshot> --base <rev>` for a change that can move rows: the ten parity tables of the head against the base's.
  Zero delta is the default.
- **A named delta when results are meant to change.**
  List every changed row and explain it with your own script, not with the build's own summary.
  Compare row multisets, not identities: one identity can have several rows.
- **The model repository first.**
  After a rule or preset change, `bin/model-repo` shows in a second which cases changed verdict (`tests/model_repo/CASES.md`) which of the ten tables moved (`tests/model_repo/tables.toml`), and which messages moved (`tests/model_repo/messages.toml`).
  It does not replace the run at real size.
- **Same-minute pairs for speed.**
  Time base and new alternately, in the same minutes, CPU next to wall.
  A gap inside the spread is "not resolved".
  A number from a profile share or from reading code is an "estimate" until pairs confirm it.
- **Memory as physical footprint**, with RSS next to it.
- **An independent check of an agent's report.**
  Rerun its repros and recompute its key numbers before calling them verified.
  Several reports in this project were confidently wrong (a vacuous "equal", a wrong cause, a count from the wrong environment).
- **Determinism and portability** at the end of a phase: seeds and thread counts; macOS and Linux give the same keys and tables.

## Working rules

- Commit with `git commit -F <message file> -- <paths named by hand>`, after `git diff` on each path.
  Parallel agents use one git worktree each.
- Conventional commits; the body says why.
- In prose, write the tool as "Hoglint", like Ruff or Turbo. Literal uses stay lowercase: the command, the package, file names, config keys, rule IDs, paths and the messages the tool prints.
- Pushes and pull requests happen under the owner's go; each release tag needs the owner's go.
- Code is boring and easy to read.
  A rule type is declared once, on its class; derive the schema, the plan and the generator from it.
- Every addition names the caller that acts on its answer and the decision it replaces: a rule kind, a command, a flag, a config key, a column, a pack.
  An answer nobody acts on is not added.
  `[review]`
