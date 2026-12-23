# Hoglint

Hoglint is a boundary linter for large Python and Django monorepos, built at PostHog.

It reads every Python file of a repo and builds one graph of the couplings between its packages: imports, dotted paths in strings, Django model and settings references, and more.
It checks that graph against rules that you write in TOML.
Existing violations go into a generated ledger file, so a rule can block new problems on the first day, before the old ones are fixed.

A Rust engine extracts the facts and judges the rules.
A thin Python command line runs it.

## Install

```sh
uv add --dev hoglint
uv run hoglint check
```

The wheel holds the Python package, the native module and the fact extractor, so you do not need a Rust toolchain.
Wheels exist for Linux (x86_64 and aarch64, manylinux) and macOS (arm64 and x86_64).
Hoglint needs Python 3.14 or newer.

## Configure

Hoglint reads `hoglint.toml` at the root of the repo.
The config can extend the built-in Django pack (`extends = ["hoglint:django"]`) and presets of your own.
The root config says what the repo is: `[discovery]`, a pack's section such as `[django]`, `[registries]`, `[providers]`, `[ledger]`, `[engine]` and `[outputs]`.
A preset holds policy only (fields, assignments, zones, exports, rules, levels and the like), and each policy key has one home among the repo's own files.
`hoglint explain-config` prints the expanded config, with the source of each key.

`[discovery] external` names the third-party packages whose sources a run reads, such as `django`.
Hoglint reads them from the project's Python, which need not be the one Hoglint runs in, so `uvx --from hoglint==<pin> hoglint check` works next to the project's venv.
The project's Python is `[discovery] python` (a path to an interpreter, relative to the repo root or absolute), else `$VIRTUAL_ENV` when it is set, else `.venv` in the repo when it is a venv, else the interpreter Hoglint runs in.
A set `$VIRTUAL_ENV`, or a `.venv` with `pyvenv.cfg`, whose interpreter is missing or a dangling link is an error.
A `.venv` that git tracks in any form, or a link from `.venv` into the repo's tree, is never run: Hoglint runs no interpreter the tree holds unless the config names it.
`[discovery] python` is trusted as `[engine] install` and plugin modules are: the config names it on purpose, and Hoglint runs it.

## Commands

| Command | What it does |
|---|---|
| `hoglint check` | Runs every rule on the working tree. |
| `hoglint check --index` | Checks the staged snapshot. This is what the pre-commit hook runs. |
| `hoglint check --write-ledger` | Rewrites the ledger from the scan. It adds new lines only with `--record-growth`. It keeps the level line of a group that no longer passes the level and exits 1; a person who lets the group lose the level passes `--drop-levels`. |
| `hoglint ledger shrink` | Removes stale ledger lines. It never adds a line. It keeps the level line of a group that no longer passes the level and exits 1; a person who lets the group lose the level passes `--drop-levels`. |
| `hoglint compare --base <ref>` | Checks a pull request against the merge base of `<ref>`. |
| `hoglint check --json`, `hoglint compare --base <ref> --json` | Print one JSON object (format 1, or 4 for `check --index --lines`) instead of the text: the verdict, every finding, unknown and problem, and compare's sections, none cut, with the same exit code. `--json-out <path>` prints the text and writes the same object to a file. `hoglint help json` describes the keys. |
| `hoglint explain <rule>` | Prints the page of a rule. It also explains the labels of a path or module. |
| `hoglint query --by owners` | Lists open findings and accepted debt, grouped by owners, by target or by package (`--by package`, the package label of the module a line comes from). `--json` prints the counts per group, status and rule as one JSON object. A status is `new` (it blocks), `advisory` (its rule never blocks) or `accepted` (in the ledger). |
| `hoglint map` | Prints the dependents map of the repo's Python files. It runs no rule. |
| `hoglint watched` | Prints, for each group of a level, whether it claims and passes the level and which files it watches, as one JSON object, with each limit site: a place where a written limit means the reading does not follow the code. `covers` names, as patterns, the files the run analyzes at all. `--map` adds the dependents map from the same run. |
| `hoglint ci report <json file> --stderr <file> --status <exit> [--base <rev>]` | Shows the JSON of `check` or `compare` in a GitHub Actions step: annotations on the lines a pull request changes, a step summary and the full log. Always exits 0; the check's own exit decides the step. |
| `hoglint ci facts stage <dir>`, `hoglint ci facts install <archive> <staging dir>` | Copy the fact databases out for upload, and install a downloaded zip of them after checking it as untrusted input, so a pull request's run does not extract every file again. `hoglint help ci` describes both commands and what a workflow keeps for itself. |
| `hoglint --version` | Prints the installed version. |

## Exit codes

| Exit | Meaning |
|---|---|
| 0 | Clean. |
| 1 | Violations: new findings, code growth, a ledger that is not equal to the scan, or a stale exception. |
| 2 | Hoglint cannot decide: new code that it cannot judge, a base that pins no Hoglint, or a config error. |
| 3 | Hoglint could not run. It prints one line that says why. For `compare`, also a base engine that cannot install, start or answer: the change was not judged, and the full output says why. |

## Installing the base engine for `compare`

When an installed Hoglint needs another engine version, the default installer reads the base
commit's `uv.lock` (or the file named by `[engine] lock`). It follows runtime dependencies
and requested extras. With no hashes in that set, the default installs by engine version as before.

If any package in that set has hashes, every package needs a single pin and at least one SHA-256
hash. Hoglint passes the locked versions and hashes to `uv` and disables source builds. A build
backend could otherwise run code outside the lock. A changed set of pins or hashes gets a
separate cached install.

For verified installs, Hoglint runs uv with `--no-config`. It reads only index names and URLs
from the base commit's `uv.toml` (`[[index]]`) or, if absent, `pyproject.toml` (`[[tool.uv.index]]`).
When an index URL matches a locked registry, Hoglint passes its name to uv so named-index
credentials work for both the default index and additional indexes. Hoglint removes
`UV_CONFIG_FILE`, `UV_EXCLUDE_NEWER`, `UV_EXCLUDE_NEWER_PACKAGE` and `UV_OVERRIDE` from
the installer's environment. Other uv environment settings still apply, including TLS
(`UV_NATIVE_TLS`), keyring (`UV_KEYRING_PROVIDER`) and index credentials
(`UV_INDEX_<NAME>_USERNAME` and `UV_INDEX_<NAME>_PASSWORD`).

Hoglint uses the registries recorded for the engine and its dependencies. A sole unnamed PyPI
registry or no registry leaves uv's default index in place. For a mirror or multiple
registries, the first registry (engine first) becomes the default. With multiple registries,
uv searches across them for the pinned versions. A wheel can come from any of those
indexes if its hash matches. The lock does not bind each package to a single index.

`compare` exits 3 and names the package when a hash is missing, a file fails verification or
no compatible wheel is available. The lock check follows all dependency edges before `uv`
selects packages for the project's Python. It therefore also refuses multiple pins for one
package split by environment markers, or a Git or local path dependency without a hash, even
if that dependency applies only on another platform.

An explicit `[engine] install` command still controls its own verification. When the base pins
the version already running, Hoglint uses that engine without installing anything.

## The pre-commit hook

`hoglint help hook` prints what the hook checks, what each exit code means for the commit, and what to do about each problem.

## Develop

To build from a checkout, see `AGENTS.md`: `bin/build` builds the extractor and the native module with the pinned Rust toolchain.
