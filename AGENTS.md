# hoglint: notes for agents and engineers

Hoglint is a boundary linter for large Python and Django monorepos, built at PostHog.
It extracts facts from every Python file, links them into one graph of couplings, and judges that graph against rules written in TOML, with existing debt carried in a generated ledger.
A Rust engine does the per-row work behind a thin Python shell (PyO3); it alone builds the graph.

## Read before you change the design

The design was worked out over a week of reviews, spikes and second opinions.
Most ideas that look obviously right were already weighed.

- `docs/design/README.md`: the current design, one page per topic, and how to use it.
- `docs/design/traps.md`: ideas that look right and were turned down.
- `docs/design/glossary.md`: the words of the code, the config and the docs that plain English does not explain.
- `docs/history/decision-log.md` (D1 to D21), `decision-log-2.md` (D22 to D47) and `decision-log-3.md` (D48 to D70, then D100, D127 to D144, D150 to D162, D167 and D173 to D177): the published decisions in order; the numbers between are not published.
- `docs/research/README.md`: the studies, spikes and second opinions behind the decisions.

Read each topic page's "As it stands" block first: what is true today, in plain words, before the decisions and their history.

**Before you propose a design change:** read `docs/design/<topic>.md` and `docs/design/traps.md`.
In the proposal, say what was decided before and why, and what changed since (a new measurement, a changed condition, a new decision by the owner).

**When something is decided:** add it to the topic page (Decided, Why, Considered and rejected) and append an entry to the newest decision log file, with the next D-number, the date, and who decided.

## Fixed principles

These hold for every change.
A change that breaks one is a design change for the owner, not a refactor.

1. **Nothing deletes an edge.**
   Ledger lines and exceptions decide whether a finding blocks; they never remove an edge from reach, cycle or impact views.
2. **Unknown is never clean.**
   A parse failure, an unresolved name, an unsupported form or an exhausted budget is a stored obligation.
   An incomplete run exits 2, never 0.
   A column, key or file the engine cannot read is an error, not an empty answer.
3. **A cache problem is never a wrong answer and never a failed run.**
   It may only cost time.
   Keys come from the bytes actually read; a miss is never an error; a corrupt store is moved aside.
4. **Core holds no framework or company name.**
   Django lives in the Django pack, PostHog in its pack and preset.
   A pack is a directory of `hoglint/packs/` with its `pack.toml`, loaded only by a config's `extends = ["hoglint:<name>"]`; the rest of `hoglint/` imports no pack.
   A pack's Rust part lives under `src/link/packs/<name>/` with its binding entry; the crate outside `src/link/packs/` names no framework.
   A pack written in Python needs no crate change; a Rust pack needs a crate change and a wheel release.
   The engine's word for a public surface is `export`, not "facade".
5. **One engine; a change moves no row it does not name.**
   The native engine builds the graph and judges every rule; Python words its rows and holds the rule metadata and the steps with no Rust twin.
   Rule judgment and edge values are written once, in Rust.
   Module and symbol labels, entity-selector evaluation and the label glob dialect have a Python twin, which serves wording, `explain`'s sources, owners at report time and entity selection.
   The twin tests hold the two sides equal, and a change to these is written on both sides.
   A change to rows or words is a named delta against the model repository's stored rows, tables and messages, the stored rule runs (`tests/native/stored_rows.json`, and one generated config per rule mode in `generated_runs.jsonl`), the stored sample of `explain` (`tests/model_repo/explained.txt`), the slot table test and the real-size compare with a base.
6. **Every run is exact.**
   Any reuse of a stored answer must equal a full run, and an oracle must prove it.
7. **The seam rule.**
   Python hands Rust the config and the snapshot once and gets back rows it prints.
   A call per row, or an object per row that nobody prints, is the defect to look for.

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
- `bin/parity <monorepo root>` runs each old boundary tool of the PostHog monorepo (tach, its map, the import-linter contracts, the crossings scanner, the product lint's isolation checks, the migration invariant test) and Hoglint on the same tree, and prints one verdict per tool: equal, explained, or unexplained.
  A difference is explained only by a reason that code checks for that item; the file per tool lists every difference with its reason.
  Set `HOGLINT_PYTHON` to the monorepo's own interpreter, which holds the old tools.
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
