# 11. The own repo and packaging

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 11, 2026. Adoption in the PostHog monorepo (cutover order, CI wiring, PR plan) is not published and is not part of this page.

## As it stands

- Hoglint has its own repo with a GitHub remote; changes land there as pull requests.
- One abi3 wheel ships the package, the native module and the `hoglint-facts` binary; it needs Python 3.14 or newer and no Rust.
- A consuming repo pins the wheel and keeps its root config, preset, ledger and exceptions, and no Hoglint Python.
- PostHog's preset lives in the PostHog monorepo; the copy here is the model repository's test data.
- A release is a version commit and a `v<version>` tag the owner pushes; CI then builds the wheels and publishes them to PyPI.
- When the base pins another version, `compare` installs it with its dependencies under the cache root and runs it under the project's Python (D232), which is the head's interpreter when Hoglint runs inside the project's venv.
- A base with a config that pins no Hoglint makes `compare` exit 2 (undecided).
- A base engine that cannot install, start or answer, a pinned engine this run cannot find, or a base scan with a producer failure the head lacks, makes `compare` exit 3 (not judged), with its full output and the reason under "base engine could not run (not judged)".
- An installed engine refuses a tree that pins another Hoglint version: `check`, `check --index` and `compare` exit 3 with "hoglint X is installed, this tree pins Y; run `uv sync`".
- The Rust toolchain is pinned; both crates share one strict lint table, and CI runs `cargo deny`.
- `ty` reports zero diagnostics, and CI tests Python 3.14 and 3.15.
- Pushes and pull requests happen under the owner's go; each release tag needs the owner's go.

## Decided

**Hoglint gets its own repo** (owner's proposal, Nov 9; D15).
- Timing (owner, Nov 9): first stabilize the split between Rust and Python and the pack API, then move.
- The owner confirmed the move on Nov 10.
- Done on Nov 11 (D15 step 2): 256 commits replayed from the monorepo folder that held Hoglint.
  Each kept the old commit's tree for the folder, its author, dates and message.
  The head tree is equal to the old folder's tree.
  One commit was skipped, because it changed only the monorepo's root config.

**What lives where** (D15; "Every pack in the wheel", owner, Nov 17):
- The Hoglint repo: all Rust (facts, link, evaluator, the PyO3 module), the generic core and every pack, each under `hoglint/packs/<name>/` with its `pack.toml` (Django; PostHog: `drives`, the owners provider, name lists).
  It ships one abi3 wheel.
- A consuming monorepo: its preset, the root `hoglint.toml` (which extends the packs it uses, such as `hoglint:posthog`), and the ledger and exceptions files.
  It pins the wheel and holds no Hoglint Python.
  The root config holds the repo's facts and the preset its policy (D144).
- The PostHog preset lives in the PostHog monorepo (`tools/hoglint/presets/posthog.toml`).
  The copy that stayed here is the model repository's test data (`tests/model_repo/repo/tools/hoglint/presets/posthog.toml`), written like PostHog's and not PostHog's policy (owner, Dec 2; D144).
  `bin/prove --real` reads each snapshot's own preset.

**compare's base engine** (architect, Nov 17):
- When the base commit pins another Hoglint version, `compare` installs that version with its dependencies (`[engine] install`, by default `uv pip install --python {python} --target {target}`) into `engines/` under the cache root, one per version of the project's Python, since the dependencies' compiled parts fit one. The install lists its distributions in a file written last, and a kept install is reused only when every listed one is whole.
  D251 adds a digest of sorted pins and archive hashes to the directory name for verified installs. The implicit default passes them to `uv pip install --no-config --require-hashes --no-build --constraints -` on stdin. The installer drops `UV_CONFIG_FILE`, `UV_EXCLUDE_NEWER`, `UV_EXCLUDE_NEWER_PACKAGE` and `UV_OVERRIDE`. It keeps transport and authentication settings from the environment. A mirror uses `--default-index`. Matching registry URLs keep their names from the base commit’s `uv.toml` or `pyproject.toml` for named-index credentials. For multiple registries in the engine graph, the first is the default and the rest use `--index` with `--index-strategy=unsafe-best-match`. Exact versions and hashes apply across indexes. Source builds could run an unverified build backend. Partial hashes fail with the package name. Hashless installs and explicit commands keep their original cache and command.
  Until D232 the install was `--no-deps` into `engines/<version>`, a name the current engine never reads.
  It installs it for and runs it under the project's Python (D232; the head's interpreter before), so both engines read the same third-party sources: an older engine reads its own interpreter's site-packages, so under `uvx` it would read none.
  The project's Python runs it with the install as a site directory (`RUN_INSTALLED`), so the `.pth` files of its dependencies run: meteorjson provides `orjson` through one, which a directory on `PYTHONPATH` alone never runs.
  A project's Python the pinned version does not support fails the install, and `compare` exits 3 naming the engine's version and the Python's.
- A base scan with a producer failure that the head scan does not have makes `compare` exit 3 (not judged; it was exit 2 until the Dec 8 review).
  Such a base is no reference for the head's unknowns.
- An installed engine runs the base pin wherever it is installed, also from a virtual environment inside the checkout (fix, Dec 2).
  Only a source checkout whose crate sits inside the repo runs the base's own sources; when the base holds no engine there but pins one, `compare` does not judge the change (exit 3 since the Dec 8 review, exit 2 before) and gives the reason and the remedy: run an installed engine outside the repo, as CI does, or pass `--base-engine current` (fix, Dec 3).

**The engine is the one the judged tree pins** (builder, Dec 8, on the Dec 8 review; D192).
- An installed engine reads the judged tree's `[engine] lock`: the index's for `check --index`, the head commit's for `compare --head`, else the working tree's, which `uv sync` installs from. When it pins another Hoglint version, the command exits 3 (could not run) with one line: "hoglint X is installed, this tree pins Y; run `uv sync`".
- A tree that pins no Hoglint is judged as before; a source checkout runs whatever it is and is not asked.
- Why: a repo pinning 9.9.9 judged by 0.3.6 passed with no notice, and a stale venv in a pre-commit hook judged commits that pin a newer engine.
- Considered and rejected: HEAD's lock for a plain `check` of HEAD's tree. The lock is no run input, so after a bump and `uv sync` the working tree's lock names the installed engine and HEAD's does not.

**A base engine that cannot run leaves the change not judged: exit 3** (builder, Dec 8, on the Dec 8 review, wave 2; D206).
- Every base-engine failure exits 3 with its message and the full report: an install that fails or leaves a file out, an engine that does not start, gives no id, fails its scan or writes a summary this engine cannot read, a lock this run cannot read, a pin a source checkout cannot find in the base, a base scan with a producer failure the head lacks, and a base scan of the head that cannot judge moves.
- Exit 2 stays for a real incomplete answer about the code: a blocking unknown of the head's own run comes first, and so does an unknown the head adds to base code under the head's engine (introduced or ambiguous): a failed base engine never hides it. A failing head check with nothing that blocks exits 1. The base failure is reported beside either. A base with a config that pins no Hoglint stays exit 2 (D191): it is the base's config, not an engine that failed.
- The text says `base engine could not run (not judged): <reason>` and the verdict `the change was not judged: the base engine could not run`; JSON keeps the reason in `base.failure`, with `verdict` `not-judged`.
- Why: PostHog's pre-push hook blocks on exit 2 and continues on exit 3, and its CI told the two apart only by the words "the base engine". A broken base engine says nothing about the change, so it must not block a push; CI's own run still fails on any exit but 0.

**A base with a config but no pin is undecided** (builder, Dec 8, on the Dec 8 review; D191).
- `compare` exits 2 ("base scan failed") when the base has a config but its lock pins no Hoglint, and names the way out: pin it, or `--base-engine current`. Only a base with no config predates Hoglint and skips the growth check.
- Considered and rejected: scanning such a base with the current engine unasked. It would decide where the base's own engine is unknown; `--base-engine current` already does it when a person asks, as for a pinned engine a source checkout cannot find.

**Packaging** (a separate crate; owner, Nov 9):
- A prebuilt, pinned wheel.
  Developers need no Rust compiler.
- Release wheels are built in a manylinux container; only a pushed `v*` tag publishes them.
  Local builds use `--compatibility linux` (D32, "Local builds").
- The toolchain is pinned by `rust-toolchain.toml`.
  Older cargo versions are too old for the ruff crates Hoglint uses.
- Rust lints are one `[workspace.lints]` table for both crates (Dec 2): clippy `pedantic` with a few named allows, plus restriction lints; a lint exception in code is an `#[expect]` with a `reason`.
- `rustfmt.toml` pins the 2024 style edition. `imports_granularity` and `group_imports` are nightly-only, so stable rustfmt ignores them and they are left out.
- CI runs `cargo deny check` with `deny.toml` (Dec 2): known advisories fail, licenses come from an allowlist of the ones in use, duplicate versions warn, and crates come from crates.io only.

**The remote and releases** (owner).
- The repo has a GitHub remote.
  Pushes and pull requests happen under the owner's go; each release tag needs the owner's go.
- A release is one version commit and a `v<version>` tag on it.
  `.github/workflows/wheels.yml` builds the wheels on main and on tags; only a pushed `v*` tag publishes them to PyPI and creates the GitHub release.

## Why

- A lock can change an allowed file or a dependency without changing the engine version. Reusing an earlier install by version alone would skip verification (D251).

- Own repo: frequent coordinated source changes between the tool and the monorepo do not happen.
  Hoglint can iterate, release and build on its own, and the monorepo pins a version.
  `compare` can then run its base engine from the base pin.
- The base engine in the project's environment: Hoglint reads third-party sources, such as Django's, from the project's site-packages, and an engine older than D232 from its own interpreter's.
  A base scan in another environment is not comparable with the head scan.
- Prebuilt wheel: a Rust workspace member built locally conflicted with the dev environment's older cargo.
- The generic core and the Django pack become physically separate from PostHog's preset.
- Every pack in the wheel: packs no longer sit in two places with two load routes, the engine id and the base pin cover each pack's code, and a run needs no repo root on `sys.path`.

## Considered and rejected

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| Add hash flags to every installer | Project commands have their own syntax and trust policy. Only the default invokes uv directly. | Driver, Dec 15 | D251 |
| A Rust crate inside the monorepo's `rust/` workspace | Toolchain conflict; coupled CI steps | Plan default; separate crate (owner, Nov 9) | `docs/research/adversarial-reviews.md` |
| Repack everything the source repo holds when extracting history | When extracting history from a partial clone, pack only the objects the new history reaches | Architect, Nov 11 | `docs/history/decision-log-3.md` |
| The PostHog pack as the monorepo's own plugin ("The PostHog pack's home", Nov 10) | Packs in two places, loaded two ways | Owner, Nov 17 | not published |
| The base engine run by `uv run --no-project --with hoglint==<base pin>` | That environment holds only hoglint, so the Django pack's producers fail on the base, and the head's unknowns look introduced | Architect, Nov 17 | not published |

## Open (the owner's calls)

- **History cleanup:** some replayed commits do not build alone, carry another phase's files, or have messages with numbers later corrected.
  Squashing the build-agent rounds is not decided; the architect's view is to keep them.
- Repo state after the move (Nov 11):
  - `requires-python` is 3.14 or newer, because `ledger/scan.py` and `store.py` import `compression.zstd`; CI tests 3.14 and 3.15;
  - `ty` reports zero diagnostics on the whole tree (Dec 2: before, a baseline that a change could not raise);
  - ruff's `src = ["src"]` is a workaround;
  - the PostHog owners provider imports a monorepo package, so two tests fail in the repo's own environment.
- Closed (D144, Dec 2): the PostHog preset lives in the monorepo; this repo keeps a copy only as the model repository's test data. The PostHog pack stays (owner, Nov 17).

## Sources

`docs/history/decision-log.md` (D15); `docs/history/decision-log-2.md` (D32, "The PostHog pack's home"); `docs/history/decision-log-3.md` (D15 step 2, D68, D144); `docs/research/adversarial-reviews.md`; not published (the history cleanup list, the build commands, the plan; "Every pack in the wheel", Nov 17).
